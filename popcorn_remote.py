#!/usr/bin/python3 -I
"""Popcorn Pi remote: TV remote (HDMI-CEC) -> Popcorn Pi menu and VLC.

The Pi's kernel turns CEC remote buttons from the TV into key events on
/dev/input/event0 ("vc4-hdmi-0"). This service decides where they go:

  * VLC playing     -> VLC (MPRIS): OK play/pause, Right/Left +/-10 s,
                       Up/Down +/-60 s, Back = stop and return to the menu
                       (for a movie started from the menu; otherwise Back
                       leaves fullscreen, or stops).
  * menu on screen  -> the menu, over its control socket.
  * desktop         -> the desktop, as normal; holding Back for 2 seconds
                       opens the menu.

Jump times come from ~/.config/popcorn-pi/config.ini ([player] jump_small,
jump_big). Only controls VLC and the menu; never touches files.
"""
import configparser
import os
import re
import select
import socket
import subprocess
import sys
import time

import evdev
from evdev import ecodes as e

CEC_DEV = "/dev/cec0"
INPUT_NAME = "vc4-hdmi-0"
VLC = "org.mpris.MediaPlayer2.vlc"
OBJ = "/org/mpris/MediaPlayer2"
PLAYER = "org.mpris.MediaPlayer2.Player"
HOME = os.path.expanduser("~")
CONFIG = os.path.join(HOME, ".config", "popcorn-pi", "config.ini")
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
SOCK = os.path.join(RUNTIME, "popcorn-pi.sock")
LAUNCHER = os.path.join(HOME, "bin", "popcorn-pi")
LONG_PRESS = 1.5

NAMES = {e.KEY_UP: "UP", e.KEY_DOWN: "DOWN", e.KEY_LEFT: "LEFT", e.KEY_RIGHT: "RIGHT",
         e.KEY_OK: "OK", e.KEY_ENTER: "OK", e.KEY_SELECT: "OK",
         e.KEY_BACK: "BACK", e.KEY_EXIT: "BACK", e.KEY_ESC: "BACK",
         e.KEY_PLAYPAUSE: "PLAYPAUSE", e.KEY_PLAY: "PLAY", e.KEY_PAUSE: "PAUSE",
         e.KEY_STOP: "STOP", e.KEY_FASTFORWARD: "FF", e.KEY_REWIND: "REW"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def jumps():
    c = configparser.ConfigParser(interpolation=None)
    small, big = 10, 60
    try:
        c.read(CONFIG)
        small = c.getint("player", "jump_small", fallback=10)
        big = c.getint("player", "jump_big", fallback=60)
    except (configparser.Error, ValueError):
        pass
    return small, big


# ------------------------------------------------------------- menu socket
def menu(cmd):
    """Send a command to the menu; returns its state, or None if it isn't running."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.5)
    try:
        s.connect(SOCK)
        s.sendall((cmd + "\n").encode())
        return s.recv(64).decode().strip() or None
    except OSError:
        return None
    finally:
        s.close()


def open_menu():
    if menu("show") is None and os.path.exists(LAUNCHER):
        env = dict(os.environ)
        env.setdefault("WAYLAND_DISPLAY", "wayland-0")
        env.setdefault("XDG_RUNTIME_DIR", RUNTIME)
        subprocess.Popen([LAUNCHER], env=env, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


# ------------------------------------------------------------- VLC (MPRIS)
TARGET = [VLC]


def vlc_names():
    r = subprocess.run(
        ["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.DBus",
         "/org/freedesktop/DBus", "org.freedesktop.DBus.ListNames"],
        capture_output=True, text=True, timeout=5)
    names = re.findall(r'string "(org\.mpris\.MediaPlayer2\.vlc(?:\.instance(\d+))?)"', r.stdout)
    # newest VLC first: a second VLC registers as ...vlc.instance<pid>
    return [n for n, _ in sorted(names, key=lambda x: int(x[1] or 0), reverse=True)]


def dbus(*args, reply=False):
    cmd = ["dbus-send", "--session", "--type=method_call", f"--dest={TARGET[0]}", OBJ]
    if reply:
        cmd.insert(2, "--print-reply")
    r = subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=5)
    return r.stdout


def vlc_running():
    names = vlc_names()
    if names:
        TARGET[0] = names[0]
    return bool(names)


def seek(sec):
    dbus(f"{PLAYER}.Seek", f"int64:{int(sec * 1_000_000)}")


def vlc_back(from_menu):
    if from_menu:                       # started from Popcorn Pi: quit, menu comes back
        dbus("org.mpris.MediaPlayer2.Quit")
        return "quit (back to menu)"
    out = dbus("org.freedesktop.DBus.Properties.Get", "string:org.mpris.MediaPlayer2",
               "string:Fullscreen", reply=True)
    if "boolean true" in out:
        dbus("org.freedesktop.DBus.Properties.Set", "string:org.mpris.MediaPlayer2",
             "string:Fullscreen", "variant:boolean:false")
        return "fullscreen off"
    dbus(f"{PLAYER}.Stop")
    return "stop"


def vlc_key(name, from_menu):
    small, big = jumps()
    acts = {
        "OK": lambda: dbus(f"{PLAYER}.PlayPause"), "PLAYPAUSE": lambda: dbus(f"{PLAYER}.PlayPause"),
        "PLAY": lambda: dbus(f"{PLAYER}.Play"), "PAUSE": lambda: dbus(f"{PLAYER}.Pause"),
        "STOP": lambda: dbus(f"{PLAYER}.Stop"),
        "RIGHT": lambda: seek(small), "FF": lambda: seek(small),
        "LEFT": lambda: seek(-small), "REW": lambda: seek(-small),
        "UP": lambda: seek(big), "DOWN": lambda: seek(-big),
        "BACK": lambda: vlc_back(from_menu),
    }
    if name in acts:
        res = acts[name]()
        log(name, "-> VLC", res if isinstance(res, str) else "")


# ------------------------------------------------------------- CEC
def cec_setup():
    """Register as a playback device so the TV sends us remote buttons."""
    subprocess.run(["cec-ctl", "-d", CEC_DEV, "--playback", "-o", "RaspberryPi"],
                   capture_output=True, timeout=15)


def announce_active():
    """Tell the TV the Pi is the active source (needed for key routing)."""
    out = subprocess.run(["cec-ctl", "-d", CEC_DEV], capture_output=True, text=True,
                         timeout=15).stdout
    m = re.search(r"Physical Address\s*:\s*([0-9a-f.]+)", out)
    if m and m.group(1) != "f.f.f.f":
        subprocess.run(["cec-ctl", "-d", CEC_DEV, "--active-source",
                        f"phys-addr={m.group(1)}"], capture_output=True, timeout=15)
        return m.group(1)
    return None


def find_device():
    for p in evdev.list_devices():
        d = evdev.InputDevice(p)
        if d.name == INPUT_NAME:
            return d
        d.close()
    return None


def main():
    cec_setup()
    log("started")
    dev, grabbed, last_check, last_vlc_check = None, False, 0.0, 0.0
    state, vlc, back_down, back_fired = None, False, None, False
    while True:
        try:
            if dev is None:
                dev = find_device()
                if dev is None:
                    time.sleep(5)
                    continue
                log("listening on", dev.path)
            now = time.monotonic()
            if now - last_check > 0.5:
                last_check = now
                state = menu("status")              # playing / visible / hidden / None
                if state == "playing" and vlc and now - last_vlc_check < 1.5:
                    vlc_now = True
                elif now - last_vlc_check > 1.5 or state == "playing":
                    last_vlc_check = now
                    vlc_now = vlc_running()
                else:
                    vlc_now = vlc
                if vlc_now and not vlc:
                    pa = announce_active()
                    log("VLC open: remote controls VLC", f"(active source {pa})" if pa else "")
                elif vlc and not vlc_now:
                    log("VLC closed")
                vlc = vlc_now
                want = vlc or state == "visible"
                if want and not grabbed:
                    dev.grab()
                    grabbed = True
                elif grabbed and not want:
                    dev.ungrab()
                    grabbed = False
            r, _, _ = select.select([dev.fd], [], [], 0.5)
            if not r:
                continue
            for ev in dev.read():
                if ev.type != e.EV_KEY or ev.code not in NAMES:
                    continue
                name = NAMES[ev.code]
                # long press of Back on the desktop opens the menu
                if name == "BACK" and not vlc and state != "visible":
                    if ev.value == 1:
                        back_down, back_fired = time.monotonic(), False
                    elif back_down and not back_fired and time.monotonic() - back_down >= LONG_PRESS:
                        back_fired = True
                        log("long Back -> open menu")
                        open_menu()
                        last_check = 0
                    continue
                if vlc and ev.value == 1:
                    vlc_key(name, state == "playing")
                    last_check = 0
                elif state == "visible" and name in ("UP", "DOWN", "LEFT", "RIGHT", "OK", "BACK"):
                    if ev.value == 1:
                        menu("key " + name)
                    elif ev.value == 2 and name in ("UP", "DOWN"):     # button held down
                        menu("key %s hold" % name)
        except (OSError, subprocess.SubprocessError) as ex:
            log("error:", ex, "- retrying")
            try:
                if dev is not None:
                    dev.close()
            except OSError:
                pass
            dev, grabbed = None, False
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
