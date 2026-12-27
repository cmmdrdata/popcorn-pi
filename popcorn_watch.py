#!/usr/bin/python3 -I
"""Popcorn Pi watcher (runs as root): tells the menu to reopen when

  * a VNC viewer connects            (wayvnc control socket)     -> "trigger vnc"
  * a screen is plugged into HDMI    (HDMI jack / CEC address)   -> "trigger hdmi"
  * the TV turns on or switches its input to the Pi (HDMI-CEC)   -> "trigger tv_input"
  * the TV turns off / goes to standby (HDMI-CEC)                -> "trigger tv_off"
    (the menu pauses the movie and saves its position)

It only sends these one-word requests to the menu's control socket; the menu
decides what to do (it ignores them while a movie plays, or if that trigger is
turned off in its config.ini). Reading CEC traffic and the VNC socket needs
root, which is why this is a separate, very small system service.

    popcorn_watch.py --user pi
"""
import argparse
import pwd
import re
import select
import socket
import subprocess
import threading
import time

import evdev
from evdev import ecodes as e

WAYVNC_SOCK = "/run/wayvnc/wayvncctl.sock"
CEC_DEV = "/dev/cec0"
DEBOUNCE = 20          # seconds between two reopen requests for the same reason
POWER_POLL = 20        # seconds between TV power checks


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Watcher:
    def __init__(self, user):
        self.sock = f"/run/user/{pwd.getpwnam(user).pw_uid}/popcorn-pi.sock"
        self.last = {}
        self.lock = threading.Lock()

    def trigger(self, reason, detail=""):
        with self.lock:
            now = time.monotonic()
            if now - self.last.get(reason, -1e9) < DEBOUNCE:
                return
            self.last[reason] = now
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        try:
            s.connect(self.sock)
            s.sendall(f"trigger {reason}\n".encode())
            log(f"{reason} ({detail}) -> menu:", s.recv(64).decode().strip())
        except OSError as ex:
            log(f"{reason} ({detail}): menu not reachable ({ex})")
        finally:
            s.close()

    # ---------------------------------------------------------------- VNC
    def vnc(self):
        while True:
            try:
                p = subprocess.Popen(["wayvncctl", "--socket", WAYVNC_SOCK, "--wait",
                                      "--reconnect", "--json", "event-receive"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in p.stdout:
                    if "client-connected" in line:
                        self.trigger("vnc", "viewer connected")
                p.wait()
            except OSError as ex:
                log("vnc watch:", ex)
            time.sleep(10)

    # ---------------------------------------------------------------- HDMI jack
    def jack(self):
        while True:
            devs = []
            try:
                devs = [evdev.InputDevice(p) for p in evdev.list_devices()]
                keep = []
                for d in devs:
                    (keep.append(d) if d.name.endswith("HDMI Jack") else d.close())
                devs = keep
                if not devs:
                    time.sleep(30)
                    continue
                fds = {d.fd: d for d in devs}
                while True:
                    r, _, _ = select.select(list(fds), [], [])
                    for fd in r:
                        for ev in fds[fd].read():
                            if ev.type == e.EV_SW and ev.value == 1:
                                self.trigger("hdmi", fds[fd].name + " plugged in")
            except OSError as ex:
                log("hdmi watch:", ex)
                for d in devs:
                    try:
                        d.close()
                    except OSError:
                        pass
                time.sleep(10)

    # ---------------------------------------------------------------- CEC
    def our_pa(self):
        out = subprocess.run(["cec-ctl", "-d", CEC_DEV], capture_output=True, text=True,
                             timeout=15).stdout
        m = re.search(r"Physical Address\s*:\s*([0-9a-f.]+)", out)
        return m.group(1) if m else None

    def cec(self):
        while True:
            try:
                pa = self.our_pa()
                p = subprocess.Popen(["cec-ctl", "-d", CEC_DEV, "--monitor"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                msg = None
                for line in p.stdout:
                    s = line.strip()
                    ev = re.search(r"State Change: PA: ([0-9a-f.]+)", s)
                    if ev:
                        new = ev.group(1)
                        if new != "f.f.f.f" and pa in (None, "f.f.f.f"):
                            self.trigger("hdmi", f"CEC address {new}")
                        pa = new
                        continue
                    if line.startswith("Received from"):
                        msg = s
                        if re.search(r"\bSTANDBY \(0x36\)", s) and "from TV" in s:
                            self.trigger("tv_off", "TV going to standby")
                        if "REQUEST_ACTIVE_SOURCE" in s:
                            self.trigger("tv_input", "TV asked for the active source")
                        continue
                    if line.startswith(("Transmitted", "Event")):
                        msg = None
                        continue
                    if not msg or not pa:
                        continue
                    if ("SET_STREAM_PATH" in msg and s.startswith("phys-addr:")) or \
                       ("ROUTING_CHANGE" in msg and s.startswith("new-phys-addr:")) or \
                       ("ROUTING_INFORMATION" in msg and s.startswith("phys-addr:")):
                        if s.split(":", 1)[1].split()[0] == pa:
                            self.trigger("tv_input", "TV switched to the Pi")
                p.wait()
            except (OSError, subprocess.SubprocessError) as ex:
                log("cec watch:", ex)
            time.sleep(10)

    def power(self):
        """Poll the TV's power state; standby -> on counts as the TV turning on."""
        was_on = None
        while True:
            try:
                out = subprocess.run(["cec-ctl", "-d", CEC_DEV, "-t0",
                                      "--give-device-power-status"],
                                     capture_output=True, text=True, timeout=15).stdout
                m = re.search(r"pwr-state: ([a-z-]+)", out)
                if m:
                    on = m.group(1) in ("on", "to-on")
                    if on and was_on is False:
                        self.trigger("tv_input", "TV turned on")
                    if not on and was_on:
                        self.trigger("tv_off", "TV turned off")
                    was_on = on
            except (OSError, subprocess.SubprocessError) as ex:
                log("tv power:", ex)
            time.sleep(POWER_POLL)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="pi")
    w = Watcher(ap.parse_args().user)
    log("started; menu socket", w.sock)
    for fn in (w.vnc, w.jack, w.cec, w.power):
        threading.Thread(target=fn, daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
