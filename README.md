# Popcorn Pi

A full-screen home movie menu for the Raspberry Pi. It browses and searches every video under
your folders by **title** or by **actor**, works with the **TV remote** (HDMI-CEC), a mouse or a
keyboard, and plays the movie you pick in VLC.

## Install (on the Pi, as user pi)

```sh
git clone git@github.com:cmmdrdata/popcorn-pi.git && cd popcorn-pi && ./install.sh
```

It installs the menu at `~/popcorn-pi`, a launcher at `~/bin/popcorn-pi`, a desktop and main-menu
entry, desktop autostart, the remote service (user) and the watcher service (system).
`./uninstall.sh` removes all of that (your settings and cache are kept).

## Using it

- **On-screen keyboard** on the left: arrows move, OK types. Right from the keys goes to the list.
- **Title / Actor** (Up from the keys): search titles, or find an actor and list all their movies
  (newest first, with their character). From a movie's cast list, OK on a name shows that actor's movies.
- **OK** on a movie plays it in VLC full screen; the menu comes back when VLC closes.
- **Back**: deletes a letter, goes back to the keys, or back from an actor's movies.
- **Exit to desktop** (top right) or Esc hides the menu.

While a movie plays, the remote controls VLC: OK pause, Left/Right ±10 s, Up/Down ±60 s,
Back stops and returns to the menu.

## It comes back by itself when

- the Pi boots (desktop autostart),
- a VNC viewer connects,
- a screen is plugged into HDMI, or the TV turns on / switches its input to the Pi (CEC),
- you hold **Back** on the remote for 2 seconds on the desktop,
- you open it from the desktop shortcut or main menu.

Each trigger can be turned off in the config. Nothing pops up while a movie is playing.

## Settings

`~/.config/popcorn-pi/config.ini` (see `config.ini.example`): folders to scan (default
`/buffalo/Videos/`), folders to skip, file types, minimum size, player command, remote jump times,
text size and the reopen triggers. Press **Rescan** in the menu after editing.

## Turning it off

- Stop autostart: `rm ~/.config/autostart/popcorn-pi.desktop`
- Stop the reopen watcher: `sudo systemctl disable --now popcorn-watch`
- Or remove everything: `./uninstall.sh`

## Files

| File | What it is |
|---|---|
| `popcorn_pi.py` | the menu (GTK 3) |
| `popcorn_remote.py`, `popcorn-remote.service` | TV remote to the menu and VLC (user service) |
| `popcorn_watch.py`, `popcorn-watch.service` | reopens the menu on VNC / HDMI / TV events (root service, needed to read CEC and wayvnc) |
| `popcorn-pi.desktop` | launcher, main-menu entry and autostart |
| `config.ini.example` | default settings |
| `install.sh`, `uninstall.sh` | install / remove |

Cast lists come from the `<video>.actors.txt` files written by `find_actors.py` (in the
rpi-scripts repo). Popcorn Pi only reads your video folders; it never moves, renames or deletes files.
