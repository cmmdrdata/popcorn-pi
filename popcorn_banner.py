#!/usr/bin/python3 -I
"""Popcorn Pi time banner: where you are in the movie that's playing.

A strip along the bottom of the screen, drawn over the fullscreen video without taking
the keyboard or pausing anything:

    Groundhog Day   0:42:10 played  ·  1:11:07 left  ·  1:53:17 long  ·  ends 10:52:35 PM

Updates every second from VLC (MPRIS). popcorn_remote.py starts it on Up and stops it
on Down (SIGTERM); it also goes away by itself when VLC closes. One copy at a time.

    popcorn_banner.py            show it
    popcorn_banner.py --stop     close a running one
"""
import fcntl
import os
import signal
import sys
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gio, GLib, Gtk, GtkLayerShell  # noqa: E402

RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
PIDFILE = os.path.join(RUNTIME, "popcorn-banner.pid")
MPRIS = "org.mpris.MediaPlayer2"
CSS = b"""
window { background-color: rgba(0,0,0,0); }
.strip { background-color: rgba(12,12,16,0.78); border-radius: 14px; padding: 14px 30px; }
.title { color: #f5c518; font-size: 30px; font-weight: bold; }
.times { color: #ffffff; font-size: 30px; }
.speeds { color: #bbbbbb; font-size: 30px; }
"""
SPEEDS = [1.0, 1.5, 2.0, 2.5, 3.0]
SPEED_FILE = os.path.join(RUNTIME, "popcorn-speed-mode")   # written by popcorn_remote.py
SPEED_IDLE = 10


def hms(sec):
    sec = max(0, int(sec))
    return "%d:%02d:%02d" % (sec // 3600, sec // 60 % 60, sec % 60)


class Banner(Gtk.Window):
    def __init__(self):
        super().__init__()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        GtkLayerShell.init_for_window(self)
        GtkLayerShell.set_namespace(self, "popcorn-banner")
        GtkLayerShell.set_layer(self, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_anchor(self, GtkLayerShell.Edge.BOTTOM, True)
        GtkLayerShell.set_margin(self, GtkLayerShell.Edge.BOTTOM, 50)
        GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
            self.set_app_paintable(True)
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), css,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.get_style_context().add_class("strip")
        box = Gtk.Box(spacing=24)
        self.speeds = Gtk.Label()
        self.speeds.get_style_context().add_class("speeds")
        self.speeds.set_no_show_all(True)
        self.title = Gtk.Label()
        self.title.get_style_context().add_class("title")
        self.title.set_max_width_chars(40)
        self.title.set_ellipsize(3)                    # Pango.EllipsizeMode.END
        self.times = Gtk.Label()
        self.times.get_style_context().add_class("times")
        box.pack_start(self.title, False, False, 0)
        box.pack_start(self.times, False, False, 0)
        outer.pack_start(self.speeds, False, False, 0)
        outer.pack_start(box, False, False, 0)
        self.add(outer)
        self.missing = 0
        if self.update():
            GLib.timeout_add(300, self.update)          # quick enough to follow speed changes
            self.show_all()
        else:
            GLib.idle_add(Gtk.main_quit)

    def call(self, name, iface, prop):
        r = self.bus.call_sync(name, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties",
                               "Get", GLib.Variant("(ss)", (iface, prop)), None,
                               Gio.DBusCallFlags.NONE, 1000, None)
        return r.unpack()[0]

    def player(self):
        r = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                               "org.freedesktop.DBus", "ListNames", None, None,
                               Gio.DBusCallFlags.NONE, 1000, None)
        names = sorted(n for n in r.unpack()[0] if n.startswith(MPRIS + ".vlc"))
        return names[-1] if names else None          # the newest VLC

    def update(self):
        try:
            name = self.player()
            if not name:
                raise GLib.Error("no VLC")
            meta = self.call(name, MPRIS + ".Player", "Metadata")
            pos = self.call(name, MPRIS + ".Player", "Position") / 1e6
            status = self.call(name, MPRIS + ".Player", "PlaybackStatus")
            try:
                rate = float(self.call(name, MPRIS + ".Player", "Rate"))
            except GLib.Error:
                rate = 1.0
        except GLib.Error:
            self.missing += 1
            if self.missing >= 3:                    # VLC closed: go away
                Gtk.main_quit()
                return False
            return True
        self.missing = 0
        length = (meta.get("mpris:length") or 0) / 1e6
        title = meta.get("xesam:title") or os.path.splitext(
            os.path.basename(GLib.filename_from_uri(meta.get("xesam:url", "file:///?"))[0]))[0]
        self.title.set_text(title)
        parts = ["%s played" % hms(pos)]
        if length > 0:
            left = (length - pos) / max(rate, 0.1)        # real time left at this speed
            parts += ["%s left" % hms(left), "%s long" % hms(length)]
            if status == "Playing":
                parts.append("ends " + time.strftime("%-I:%M:%S %p", time.localtime(time.time() + left)))
        if abs(rate - 1) > 0.01:
            parts.append("%g× speed" % round(rate, 2))
        if status == "Paused":
            parts.append("paused")
        self.times.set_text("  ·  ".join(parts))
        try:
            mode = time.time() - os.stat(SPEED_FILE).st_mtime < SPEED_IDLE
        except OSError:
            mode = False
        if mode:
            cur = min(SPEEDS, key=lambda v: abs(v - rate))
            marks = ["<span foreground='#f5c518' weight='bold'>[ %g× ]</span>" % v if v == cur
                     else "%g×" % v for v in SPEEDS]
            self.speeds.set_markup("Speed:   " + "    ".join(marks)
                                   + "      ◀ ▶ change  ·  ▼ done")
            self.speeds.show()
        else:
            self.speeds.hide()
        return True


def stop():
    try:
        pid = int(open(PIDFILE).read())
        os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass


def main():
    if "--stop" in sys.argv:
        stop()
        return
    lock = open(PIDFILE + ".lock", "w")
    try:
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return                                       # already showing
    with open(PIDFILE, "w") as fh:
        fh.write(str(os.getpid()))
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
    Banner()
    Gtk.main()
    try:
        os.remove(PIDFILE)
    except OSError:
        pass


if __name__ == "__main__":
    main()
