# Popcorn Pi: notes for Claude

Full-screen GTK movie menu on the Pi 4 (address: `~/rpi-scripts/SYSTEM.md`, kept local), driven by the TV remote over
HDMI-CEC, playing movies in VLC. Hosts, drives and services: see `~/rpi-scripts/SYSTEM.md`.

## Files

| Repo file | Runs on the Pi as |
|---|---|
| `popcorn_pi.py` | the menu: `~/popcorn-pi/popcorn_pi.py` (launcher `~/bin/popcorn-pi` links to it); desktop autostart |
| `popcorn_remote.py` | user service `popcorn-remote` (CEC keys to the menu and VLC) |
| `popcorn_watch.py` | system service `popcorn-watch`, installed at `/usr/local/lib/popcorn-pi/popcorn_watch.py` (brings the menu back on boot, VNC connect, HDMI/TV on, long Back press) |
| `install.sh` / `uninstall.sh` | set all of the above up / remove it |

`~/popcorn-pi` on the Pi is a plain copy, **not a git clone**: edit here on the Mac,
`py_compile`, then `scp` the file over.

On the Pi:
- config `~/.config/popcorn-pi/config.ini`
- library cache `~/.cache/popcorn-pi/library.json` (rebuilt by a rescan at startup)
- history/resume database `~/.local/share/popcorn-pi/popcorn.db` (tables `movies`, `watches`, with `path` columns; back it up before changing paths)
- menu log `/tmp/popcorn-pi.log`

## Rules

- **Before anything visible on the TV** (restarting the menu, starting playback, switching
  input), check whether a movie is playing: VLC's MPRIS `PlaybackStatus` via `dbus-send` as
  pi with `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus`. If it is Playing, don't.
- Test playback only with home videos (e.g. search `20160301`), never downloaded releases.
- Pictures: `<video name>.jpg` next to the video wins, then poster/folder/cover, then (one-movie
  folders) the biggest picture that isn't a site advert. Posters come from `find_art.py`, cast
  lists from `find_actors.py` (both in rpi-scripts).
- Commit messages end with the Co-Authored-By line the session gives.
