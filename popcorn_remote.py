#!/usr/bin/python3 -I
"""Popcorn Pi remote: TV remote (HDMI-CEC) -> Popcorn Pi menu and VLC.

The Pi's kernel turns CEC remote buttons from the TV into key events on
/dev/input/event0 ("vc4-hdmi-0"). This service decides where they go:

  * VLC playing     -> VLC (MPRIS): OK play/pause, Right/Left +/-10 s,
                       Up = time banner (played, left, length), Down = hide it,
                       Up twice = speed: Right/Left step 1x-1.5x-2x-2.5x-3x,
                       Down/OK/Back (or 10 s idle) = done,
                       Back = stop and return to the menu
                       (for a movie started from the menu; otherwise Back
                       leaves fullscreen, or stops).
  * menu on screen  -> the menu, over its control socket.
  * desktop         -> a mouse: arrows move the pointer (faster the longer
                       they're held), OK = left click, Back = open
                       Popcorn Pi (starts it if needed); holding Back
                       1.5 s = Esc.
                       Needs /dev/uinput writable by the input group
                       (deploy/99-popcorn-uinput.rules); without it the keys
                       go to the desktop as before.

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
MOUSE_START = 1          # pointer pixels per step when an arrow is first pressed
MOUSE_MAX = 14           # ... growing to this while the arrow is held
MOUSE_RAMP = 2.0         # seconds held to reach MOUSE_MAX
MOUSE_TICK = 0.016       # seconds between steps while an arrow is held
MOUSE_RELEASE = 0.6      # stop if the TV sends no repeat or release for this long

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


# ------------------------------------------------------------- desktop mouse
class Pointer:
    """A virtual mouse (and Esc key) driven by the remote's arrows while on the desktop."""
    MOVES = {"UP": (0, -1), "DOWN": (0, 1), "LEFT": (-1, 0), "RIGHT": (1, 0)}

    def __init__(self):
        self.mouse = self.keys = None
        self.dir, self.since, self.seen, self.next = None, 0.0, 0.0, 0.0
        try:
            self.mouse = evdev.UInput({e.EV_REL: [e.REL_X, e.REL_Y],
                                       e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT]},
                                      name="popcorn-remote-mouse")
            self.keys = evdev.UInput({e.EV_KEY: [e.KEY_ESC]}, name="popcorn-remote-keys")
            log("desktop mouse ready")
        except (OSError, evdev.uinput.UInputError) as ex:
            log("no desktop mouse (%s): remote keys go to the desktop as before" % ex)

    @property
    def ok(self):
        return self.mouse is not None

    def nudge(self):
        """Move the pointer 1 px and back. A new mouse device makes the desktop show the
        pointer; VLC (and the menu) hide it again only after they see it move."""
        if not self.mouse:
            return
        for dx in (1, -1):
            self.mouse.write(e.EV_REL, e.REL_X, dx)
            self.mouse.syn()
            time.sleep(0.05)

    def key(self, name, value):
        now = time.monotonic()
        if name in self.MOVES:
            if value == 1:
                self.dir, self.since, self.seen, self.next = name, now, now, now
            elif value == 2 and self.dir == name:
                self.seen = now
            elif value == 0 and self.dir == name:
                self.dir = None
        elif name == "OK" and value == 1:
            for v in (1, 0):
                self.mouse.write(e.EV_KEY, e.BTN_LEFT, v)
                self.mouse.syn()

    def esc(self):
        for v in (1, 0):
            self.keys.write(e.EV_KEY, e.KEY_ESC, v)
            self.keys.syn()

    def stop(self):
        self.dir = None

    def tick(self):
        """Move the pointer if an arrow is held; returns how long select() may wait."""
        if not self.dir:
            return 0.5
        now = time.monotonic()
        if now - self.seen > MOUSE_RELEASE:
            self.dir = None
            return 0.5
        if now >= self.next:
            held = now - self.since
            step = int(min(MOUSE_MAX, MOUSE_START + (MOUSE_MAX - MOUSE_START) * held / MOUSE_RAMP))
            dx, dy = self.MOVES[self.dir]
            self.mouse.write(e.EV_REL, e.REL_X, dx * step)
            self.mouse.write(e.EV_REL, e.REL_Y, dy * step)
            self.mouse.syn()
            self.next = now + MOUSE_TICK
        return max(0.0, self.next - now)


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


BANNER = os.path.join(HOME, "popcorn-pi", "popcorn_banner.py")


def banner_show():
    """Up while playing: the time banner along the bottom (played / left / length)."""
    env = dict(os.environ)
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")      # the desktop's display
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={RUNTIME}/bus")
    subprocess.Popen(["/usr/bin/python3", "-I", BANNER], stdin=subprocess.DEVNULL, env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return "time banner on"


def banner_hide():
    subprocess.run(["/usr/bin/python3", "-I", BANNER, "--stop"], timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return "time banner off"


# ------------------------------------------------------------- playback speed
SPEEDS = [1.0, 1.5, 2.0, 2.5, 3.0]
SPEED_FILE = os.path.join(RUNTIME, "popcorn-speed-mode")   # present = the banner shows the speeds
SPEED_IDLE = 10
UP_TWICE = 2.0
_last_up = [0.0]


def speed_mode():
    try:
        return time.time() - os.stat(SPEED_FILE).st_mtime < SPEED_IDLE
    except OSError:
        return False


def speed_touch(on=True):
    if on:
        with open(SPEED_FILE, "w"):
            pass
    else:
        try:
            os.remove(SPEED_FILE)
        except OSError:
            pass


def get_rate():
    out = dbus("org.freedesktop.DBus.Properties.Get", f"string:{PLAYER}", "string:Rate", reply=True)
    m = re.search(r"double ([\d.]+)", out)
    return float(m.group(1)) if m else 1.0


def step_speed(d):
    r = get_rate()
    i = min(range(len(SPEEDS)), key=lambda k: abs(SPEEDS[k] - r))
    new = SPEEDS[max(0, min(len(SPEEDS) - 1, i + d))]
    dbus("org.freedesktop.DBus.Properties.Set", f"string:{PLAYER}", "string:Rate",
         f"variant:double:{new}")
    speed_touch()
    return f"speed {new:g}x"


def banner_running():
    try:
        os.kill(int(open(os.path.join(RUNTIME, "popcorn-banner.pid")).read()), 0)
        return True
    except (OSError, ValueError):
        return False


def vlc_key(name, from_menu):
    now = time.monotonic()
    if name == "UP":
        twice = now - _last_up[0] < UP_TWICE or banner_running()
        _last_up[0] = now
        if twice:
            speed_touch()
            if not banner_running():
                banner_show()
            log("UP -> speed choices")
            return
    if speed_mode():
        if name in ("RIGHT", "FF", "LEFT", "REW"):
            log(name, "->", step_speed(1 if name in ("RIGHT", "FF") else -1))
            return
        if name in ("DOWN", "OK", "BACK"):
            speed_touch(False)
            log(name, "-> speed choices closed")
            return
    small, big = jumps()
    acts = {
        "OK": lambda: dbus(f"{PLAYER}.PlayPause"), "PLAYPAUSE": lambda: dbus(f"{PLAYER}.PlayPause"),
        "PLAY": lambda: dbus(f"{PLAYER}.Play"), "PAUSE": lambda: dbus(f"{PLAYER}.Pause"),
        "STOP": lambda: dbus(f"{PLAYER}.Stop"),
        "RIGHT": lambda: seek(small), "FF": lambda: seek(small),
        "LEFT": lambda: seek(-small), "REW": lambda: seek(-small),
        "UP": banner_show, "DOWN": banner_hide,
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
    pointer = Pointer()
    time.sleep(1)                   # let the desktop pick up the new mouse, then hide its pointer
    pointer.nudge()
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
                desktop = not vlc and state != "visible"
                if not desktop:
                    pointer.stop()
                want = vlc or state == "visible" or (desktop and pointer.ok)
                if want and not grabbed:
                    dev.grab()
                    grabbed = True
                elif grabbed and not want:
                    dev.ungrab()
                    grabbed = False
            wait = pointer.tick() if pointer.ok else 0.5
            r, _, _ = select.select([dev.fd], [], [], min(wait, 0.5))
            if not r:
                continue
            for ev in dev.read():
                if ev.type != e.EV_KEY or ev.code not in NAMES:
                    continue
                name = NAMES[ev.code]
                # long press of Back on the desktop opens the menu
                # on the desktop: a tap of Back opens Popcorn Pi (starting it if it isn't
                # running); holding Back 1.5 s sends Esc instead, for closing a dialog
                if name == "BACK" and not vlc and state != "visible":
                    if ev.value == 1:
                        back_down, back_fired = time.monotonic(), False
                    elif back_down and not back_fired and time.monotonic() - back_down >= LONG_PRESS:
                        back_fired = True
                        if pointer.ok and grabbed:
                            pointer.esc()
                            log("long Back -> Esc")
                    elif ev.value == 0 and back_down and not back_fired:
                        pointer.stop()
                        log("Back -> open menu")
                        open_menu()
                        last_check = 0
                    if ev.value == 0:
                        back_down = None
                    continue
                if not vlc and state != "visible" and pointer.ok and grabbed:
                    pointer.key(name, ev.value)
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
