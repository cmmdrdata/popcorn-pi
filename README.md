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
- **Shuffle play** (first row of an actor's movie list): plays all their movies in random order,
  one after another, each from the start. Back during a movie stops the shuffle.
- **Series** (▤): the episodes of a season, or the lectures of a course, are one entry in the title
  list. OK opens it, Back closes it. Searching for an episode's own title still finds the episode.
- **✓ watched** (green, after the title): played in the last 30 days. A series shows its latest one.
- **OK** on a movie plays it in VLC full screen; the menu comes back when VLC closes.
- **Back**: deletes a letter, goes back to the keys, or back from an actor's movies.
- **Exit to desktop** (top right) or Esc hides the menu.

While a movie plays, the remote controls VLC: OK pause, Left/Right ±10 s, Up/Down show/hide the time banner,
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

## Watch history and resume

Every time you play something from the menu it records the date, time and position in a small
SQLite database, `~/.local/share/popcorn-pi/popcorn.db`:

- `movies`: one row per video: when it was last watched, how many times, and where you stopped.
- `watches`: one row per viewing: start and end time, start and end position, whether you finished.

Stop part-way (Back, closing VLC, or turning the TV off, which pauses the movie) and the next time
you pick it the menu asks **Resume from …** or **Start from the beginning**. The details panel shows
when you last watched it; recently watched movies are at the top of the list.
Look at it with e.g. `sqlite3 ~/.local/share/popcorn-pi/popcorn.db "select * from watches"`
(`sudo apt install sqlite3` for the command-line tool).

## Turning it off

- Stop autostart: `rm ~/.config/autostart/popcorn-pi.desktop`
- Stop the reopen watcher: `sudo systemctl disable --now popcorn-watch`
- Or remove everything: `./uninstall.sh`

## Files

| File | What it is |
|---|---|
| `popcorn_pi.py` | the menu (GTK 3) |
| `popcorn_remote.py`, `popcorn-remote.service` | TV remote to the menu and VLC (user service) |
| `popcorn_banner.py` | time banner over the movie (played, left, length) |
| `youtube_upload.py` | uploads home movies to YouTube as private videos; needs a one-time sign-in (see the top of the file) |
| `popcorn_watch.py`, `popcorn-watch.service` | reopens the menu on VNC / HDMI / TV events (root service, needed to read CEC and wayvnc) |
| `popcorn-pi.desktop` | launcher, main-menu entry and autostart |
| `config.ini.example` | default settings |
| `install.sh`, `uninstall.sh` | install / remove |

Cast lists come from the `<video>.actors.txt` files written by `find_actors.py` (in the
rpi-scripts repo). Popcorn Pi only reads your video folders; it never moves, renames or deletes files.
