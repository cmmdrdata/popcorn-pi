#!/usr/bin/python3 -I
"""Popcorn Pi: a full-screen home movie menu for the Raspberry Pi.

Browse and search every video under the configured folders by title or by
actor (from the <video>.actors.txt cast files), using the TV remote, a mouse
or a keyboard, and play the chosen one in VLC.

    popcorn-pi            start the menu, or bring it back if it's running
    popcorn-pi --hidden   start it without showing it
    popcorn-pi --quit     stop a running menu

Settings: ~/.config/popcorn-pi/config.ini (created with defaults on first run).
It only reads the video folders; it never moves, renames or deletes anything.
"""
import collections
import configparser
import fcntl
import hashlib
import fnmatch
import hmac
import json
import os
import random
import re
import shlex
import socket
import sqlite3
import string
import subprocess
import sys
import threading
import time
import unicodedata

APP = "Popcorn Pi"
HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(HOME, ".config", "popcorn-pi")
CONFIG = os.path.join(CONFIG_DIR, "config.ini")
CACHE_DIR = os.path.join(HOME, ".cache", "popcorn-pi")
LIBRARY_CACHE = os.path.join(CACHE_DIR, "library.json")
# other films of each movie's top-billed actors, written by find_actors.py --filmographies
FILMOGRAPHIES = os.path.join(HOME, ".cache", "find_actors", "filmographies.json")
SCORES = os.path.join(HOME, ".cache", "find_actors", "scores.json")     # Rotten Tomatoes, find_scores.py
RT_COLOR = "#ffffff"
ACTOR_PHOTOS = os.path.join(HOME, ".cache", "find_actors", "photos")      # <TMDb person id>.jpg
# credits that aren't real roles (same list as find_actors.py; older stored data may still have them)
NOT_A_ROLE = re.compile(r"^(self|himself|herself|themselves|narrator)\b|archive (footage|sound|recording)|"
                        r"\(uncredited\)", re.I)
HISTORY = os.path.join(CACHE_DIR, "history.json")
POSITIONS = os.path.join(CACHE_DIR, "positions.json")     # old JSON files, moved into DB
DB = os.path.join(HOME, ".local", "share", "popcorn-pi", "popcorn.db")
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
SOCK = os.path.join(RUNTIME, "popcorn-pi.sock")
LOCK = os.path.join(RUNTIME, "popcorn-pi.lock")

DEFAULT_CONFIG = """\
# Popcorn Pi settings. After editing, press Rescan in the menu (or restart it).

[library]
# Folders to scan. Separate several with commas, or put one per indented line.
folders = /buffalo/Videos/
# Folder names to skip (not case-sensitive; * and ? wildcards work).
# Hidden folders (names starting with a dot) are always skipped.
exclude = sample, samples, extras, featurettes, subs, subtitles, backups, lost+found, @eaDir
# File types that count as videos, and the smallest size (MB) that counts.
extensions = mkv, mp4, avi, m4v, mov, wmv, mpg, mpeg, ts, webm, flv, divx, vob, 3gp
min_size_mb = 20

[player]
# Command that plays a movie; the file path is added at the end.
command = vlc --fullscreen --play-and-exit
# Remote jumps while a movie plays, in seconds: Left/Right and Up/Down.
jump_small = 10
jump_big = 60

[playback]
# When you come back to a movie you stopped part-way: ask, always (resume without asking) or never.
resume = ask
# Pause the movie when the TV is turned off (so you can pick up where you left off).
pause_when_tv_off = yes

[display]
# Text size: 1.0 is normal for a 1080p TV; try 1.2 if it's hard to read.
font_scale = 1.0
# "Recently added" at the top of the list: how many, and how new (days) a video must be.
new_count = 15
new_days = 90
# People who can pick themselves (top row "Who:" button) and rate movies 1-5 stars,
# separated by commas. Their 4-5 star movies come first in the list. Empty: no Who button.
people =

[delete]
# 4 digits; the menu's Delete button asks for it. Empty = Delete is off.
pin =

[reopen]
# Bring the menu back (if it was closed to the desktop) when:
# a VNC viewer connects
vnc = yes
# a screen is plugged into HDMI
hdmi = yes
# the TV turns on or switches its input to the Pi (HDMI-CEC)
tv_input = yes
"""


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


# ------------------------------------------------------------------- config
def _list(v):
    return [x.strip() for x in re.split(r"[,\n]", v or "") if x.strip()]


def load_config():
    """Read config.ini; any bad or missing value falls back to its default."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if not os.path.exists(CONFIG):
        with open(CONFIG, "w") as f:
            f.write(DEFAULT_CONFIG)
    d = configparser.ConfigParser(interpolation=None)
    d.read_string(DEFAULT_CONFIG)
    u = configparser.ConfigParser(interpolation=None)
    try:
        u.read(CONFIG)
    except configparser.Error as e:
        log("config error, using defaults:", e)
        u = d

    def get(sec, key, conv):
        try:
            return conv(u.get(sec, key))
        except (configparser.Error, ValueError) as e:
            if u.has_option(sec, key):
                log(f"config [{sec}] {key}: bad value ({e}); using default")
            return conv(d.get(sec, key))

    def yes(v):
        v = v.strip().lower()
        if v in ("yes", "true", "on", "1"):
            return True
        if v in ("no", "false", "off", "0"):
            return False
        raise ValueError(v)

    def resume_mode(v):
        v = v.strip().lower()
        if v not in ("ask", "always", "never"):
            raise ValueError("ask, always or never")
        return v

    def pos_float(v):
        x = float(v)
        if not 0.5 <= x <= 3:
            raise ValueError("must be 0.5 to 3")
        return x

    return {
        "folders": get("library", "folders", _list),
        "exclude": [x.lower() for x in get("library", "exclude", _list)],
        "extensions": {"." + x.lower().lstrip(".") for x in get("library", "extensions", _list)},
        "min_size": int(get("library", "min_size_mb", float) * 1024 * 1024),
        "command": get("player", "command", shlex.split),
        "font_scale": get("display", "font_scale", pos_float),
        "new_count": get("display", "new_count", int),
        "new_days": get("display", "new_days", float),
        "people": get("display", "people", _list),
        "reopen": {k: get("reopen", k, yes) for k in ("vnc", "hdmi", "tv_input")},
        "resume": get("playback", "resume", resume_mode),
        "pause_tv_off": get("playback", "pause_when_tv_off", yes),
    }


# ------------------------------------------------------------------- library
JUNK = re.compile(
    r"\b(2160p|1080p|1080i|720p|576p|480p|360p|4k|uhd|hdr|hdr10|bluray|blu ray|brrip|"
    r"bdrip|webrip|web dl|webdl|hdrip|dvdrip|dvdscr|hdtv|pdtv|tvrip|vhsrip|"
    r"remux|x264|x265|h264|h 264|h265|h 265|hevc|xvid|divx|10bit|8bit|aac|aac2|aac5|"
    r"ac3|dts|dd5|ddp5|truehd|atmos|6ch|2ch|yify|yts|rarbg|galaxyrg|"
    r"proper|repack|internal|dual audio)\b", re.I)
YEAR = re.compile(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)")
EPISODE = re.compile(r"\b[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})\b|\b(\d{1,2})x(\d{2})\b")


def key(s):
    """Loose form for matching: no accents, lower case, letters/digits only."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower().replace("&", " and ")).strip()


def sort_key(title):
    k = re.sub(r"^\d{1,3} (?=[a-z])", "", key(title))     # "01-Dr No" sorts as "dr no"
    return re.sub(r"^(the|a|an) ", "", k)


def tidy(s):
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", s)
    s = re.sub(r"\s*-\s*$|^\s*-\s*", "", s)
    return re.sub(r"\s+", " ", s).strip(" -([,.")


def display_title(stem):
    """'Rear.Window.1954.1080p.BluRay.x265'      -> ('Rear Window', 1954)
       'Fraggle Rock S01 E21 - Gobo's Discovery' -> ("Fraggle Rock S01E21 - Gobo's Discovery", None)
       '20160301_174645'                         -> ('20160301_174645', None)"""
    s = re.sub(r"\[\s*((?:19[2-9]|20[0-4])\d)\s*\]", r" \1 ", stem)     # keep "[1999]"
    s = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", s)
    if not re.search(r"[A-Za-z]", s):            # camera files like 20160301_174645
        return stem, None
    s = re.sub(r"[._]+", " ", s)
    m = EPISODE.search(s)
    if m:
        season, ep = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        show, rest = tidy(YEAR.sub(" ", s[:m.start()])), s[m.end():]
        j = JUNK.search(rest)
        rest = tidy(rest[:j.start()] if j else rest)
        t = f"{show} S{int(season):02d}E{int(ep):02d}".strip()
        return (t + (f" - {rest}" if rest else "")) or stem, None
    year = None
    lead = re.match(r"\s*(19[2-9]\d|20[0-4]\d)\s+-\s+", s)
    if lead:
        year, s = int(lead.group(1)), s[lead.end():]
    else:
        for y in reversed(list(YEAR.finditer(s))):
            if y.start() > 0:
                year, s = int(y.group(1)), s[:y.start()]
                break
    j = JUNK.search(s)
    if j and j.start() > 0:
        s = s[:j.start()]
    return tidy(s) or stem, year


def read_actors_txt(path):
    cast = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                m = re.match(r"(.+?) \(as (.*)\)$", line)
                cast.append([m.group(1), m.group(2)] if m else [line, ""])
    except OSError:
        pass
    return cast


def read_tmdb_id(path):
    """From a cast file's first line ('# Actors: Rear Window (1954) - TMDb movie/567'):
    the TMDb movie id as a string, and the year. (None, None) if it's not a movie."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            m = re.search(r"\((\d{4})?\) - TMDb movie/(\d+)", f.readline())
            return (m.group(2), int(m.group(1)) if m.group(1) else None) if m else (None, None)
    except OSError:
        return None, None


def load_scores():
    """TMDb id (string) -> Rotten Tomatoes % for the films find_scores.py has looked up."""
    try:
        with open(SCORES) as f:
            films = json.load(f).get("films", {})
    except (OSError, ValueError, AttributeError):
        return {}
    return {k: v["rt"] for k, v in films.items() if isinstance(v, dict) and v.get("rt") is not None}


def rt_stars(pct):
    """87% -> '★★★★☆' (nearest whole star out of five)."""
    n = max(0, min(5, int(pct / 20 + 0.5)))
    return STAR * n + HOLLOW * (5 - n)


def role_text(c):
    """'as Rick', 'director', 'director, as Rick' (see Menu.index_actors), or None."""
    if c and c.startswith(DIRECTOR):
        as_ = c[len(DIRECTOR) + 1:]
        return "director" + (f", as {as_}" if as_ else "")
    return f"as {c}" if c else None


def load_filmographies():
    f = load_json(FILMOGRAPHIES, {})
    if not isinstance(f, dict) or f.get("version") != 1:
        return {"movies": {}, "people": {}}
    return f


STAR, HOLLOW = "★", "☆"
SHIFT_LABELS = ["⇧ Shift", "⇧ next", "⇪ CAPS"]      # off / next letter only / caps lock
DATED_LABEL = "Home movies with number names"
# the lists the button under the keyboard steps through with ← / → (None: everything)
SHELVES = [None, "recent", "dated", "fav", "christmas", "halloween", "auto"]
YT_UPLOAD = os.path.join(os.path.dirname(os.path.realpath(__file__)), "youtube_upload.py")
YT_STATE = os.path.expanduser("~/.local/share/popcorn-pi/youtube.json")
YT_TOKEN = os.path.expanduser("~/.config/popcorn-pi/youtube_token.json")
FAV_CAST = 6            # "main cast": the first actors listed for a movie
FAV_RT = 75             # Rotten Tomatoes % that counts as rated highly
SHELF_NAMES = {None: "All videos", "recent": "Recently watched", "dated": DATED_LABEL, "fav": "High Rated w/My Fav Actors",
               "christmas": "Christmas", "halloween": "Halloween", "auto": "Auto-postered"}
CHRISTMAS = re.compile(r"christmas|xmas|\bsanta\b|grinch|rudolph|reindeer|scrooge|frosty|snowman|"
                       r"nutcracker|polar express|jingle|\belf\b|nativity|noel|mistletoe|yule", re.I)
HALLOWEEN = re.compile(r"hallowe+n|pumpkin|hocus pocus|trick or treat|haunted|\bwitch|vampire|zombie|"
                       r"beetlejuice|addams|casper|ghostbusters|coraline|nightmare before christmas|"
                       r"frankenweenie|goosebumps|hotel transylvania|corpse bride|sleepy hollow|"
                       r"dracula|frankenstein|monster house|\bspooky", re.I)
# camera-style names: 20151217_174655, 20170326_182742_1, IMG_0684, VID_20160301_120000
NUMBER_NAME = re.compile(r"(?:(?:IMG|VID|MOV|MVI|PXL|DSC|DSCN|DSCF|GOPR|GP|CIMG|InShot|Screenrecorder)[_ -]?)?"
                         r"\d[\d_ -]*", re.I)
HOME_DATE = re.compile(r"\((\d{4}-\d{2}-\d{2})\)$")       # "Chloe Cheer (2015-12-17)"


def is_home_movie(path):
    return any(part.strip().lower() == "homemovies" for part in path.split(os.sep))


def home_date(path):
    """The recording date for a home movie: from a 20151217_174655-style name, an earlier
    rename's '(2015-12-17)', or else the file's date."""
    stem = os.path.splitext(os.path.basename(path))[0]
    m = HOME_DATE.search(stem)
    if m:
        return m.group(1)
    for m in re.finditer(r"(?<!\d)((?:19|20)\d{2})[_-]?(\d{2})[_-]?(\d{2})(?!\d)", stem):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return "%04d-%02d-%02d" % (y, mo, d)
    try:
        return time.strftime("%Y-%m-%d", time.localtime(os.stat(path).st_mtime))
    except OSError:
        return time.strftime("%Y-%m-%d")


def home_name(typed, path):
    """'chloe cheer' -> 'Chloe Cheer (2015-12-17)'; '' if nothing usable was typed."""
    t = re.sub(r"[^A-Za-z0-9 '&.,:!?_-]+", " ", typed)
    if any(c.isupper() for c in t):            # capitals typed with Shift: keep them as typed
        t = " ".join(t.split()).strip(" .")
    else:
        t = " ".join(w[:1].upper() + w[1:] for w in t.split()).strip(" .")
    return f"{t} ({home_date(path)})" if t else ""
def delete_plan(video, extensions):
    """The files that go with a video: it, and files named after it (picture, cast list,
    subtitles), unless another video shares its name."""
    d, base = os.path.split(video)
    stem = os.path.splitext(base)[0]
    try:
        names = os.listdir(d)
    except OSError:
        return [base]
    vids = {f for f in names if os.path.splitext(f)[0] == stem and os.path.splitext(f)[1].lower() in extensions}
    if len(vids) > 1:
        return [base]
    return [base] + [f for f in sorted(names) if f != base and f.startswith(stem + ".")]


def delete_pin():
    """The 4-digit PIN for Delete, read fresh from config.ini ([delete] pin = 1234)."""
    u = configparser.ConfigParser(interpolation=None)
    try:
        u.read(CONFIG)
        pin = u.get("delete", "pin", fallback="").strip()
    except configparser.Error:
        return ""
    return pin if re.fullmatch(r"\d{4}", pin) else ""


SUB_EXT = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi")
ENGLISH_WORDS = re.compile(r"\b(the|and|you|what|this|that|is|are|don't|i'm|it's|have|with)\b", re.I)


def subtitle_files(video):
    """Subtitle files VLC loads for this video (their name starts with the video's), and
    ones switched off by renaming them to <name>.off: (on, off) lists of paths."""
    d, stem = os.path.split(os.path.splitext(video)[0])
    on, off = [], []
    try:
        names = os.listdir(d)
    except OSError:
        return on, off
    for f in sorted(names):
        if f.startswith(".") or not f.startswith(stem):
            continue
        low = f.lower()
        if low.endswith(SUB_EXT):
            on.append(os.path.join(d, f))
        elif low.endswith(".off") and low[:-4].endswith(SUB_EXT):
            off.append(os.path.join(d, f))
    return on, off


def media_info(video):
    """One ffprobe look at a video: (length in seconds or None, subtitle tracks inside it as
    language codes like 'eng', 'rum', '?', the default track first)."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "format=duration:stream=codec_type:stream_tags=language:stream_disposition=default",
                              "-of", "json", video], capture_output=True, text=True, timeout=15).stdout
        info = json.loads(out or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, []
    try:
        length = float(info.get("format", {}).get("duration") or 0) or None
    except ValueError:
        length = None
    subs = [x for x in info.get("streams", []) if x.get("codec_type") == "subtitle"]
    subs.sort(key=lambda x: -x.get("disposition", {}).get("default", 0))
    return length, [x.get("tags", {}).get("language", "?") for x in subs]


def length_text(sec):
    m = int(round(sec / 60))
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{max(m, 1)} min"


LANG_NAMES = {"eng": "English", "en": "English", "rum": "Romanian", "ron": "Romanian", "spa": "Spanish",
              "fre": "French", "fra": "French", "ger": "German", "deu": "German", "ita": "Italian",
              "por": "Portuguese", "jpn": "Japanese", "chi": "Chinese", "zho": "Chinese"}


def subtitle_language(path):
    """'English' or 'not English', guessed from the first lines of a text subtitle file."""
    if not path.lower().removesuffix(".off").endswith((".srt", ".ass", ".ssa", ".vtt", ".smi")):
        return None
    try:
        with open(path, "rb") as f:
            t = f.read(30000).decode("utf-8", "replace")
    except OSError:
        return None
    lines = [l for l in t.splitlines() if l.strip() and not re.match(r"^[\d:,.\s>-]+$", l)]
    if not lines:
        return None
    return "English" if sum(1 for l in lines if ENGLISH_WORDS.search(l)) / len(lines) > 0.25 else "not English"


def read_directors(path):
    """The '# Director: A, B' line that find_actors writes (none if TMDb had none)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.startswith("#"):
                    break
                if line.startswith("# Director:"):
                    v = line.split(":", 1)[1].strip()
                    return [] if not v or v.startswith("(") else [x.strip() for x in v.split(",") if x.strip()]
    except OSError:
        pass
    return []


DIRECTOR = "\x01director"
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


def pick_image(d, names, stem, n_videos):
    """A picture for the movie: '<video name>.jpg', then poster/folder/cover, then, in a
    folder holding one movie, its biggest picture. None in collection folders."""
    # '<video name>.jpg' is this movie's own poster, even when the name holds YIFY, RARBG...
    own = {f.lower(): f for f in names if not f.startswith(".")}
    for e in IMAGE_EXT:
        if stem.lower() + e in own:
            return os.path.join(d, own[stem.lower() + e])
    # leave out site adverts that come with downloads ("WWW.YIFY-TORRENTS.COM.jpg")
    imgs = [f for f in names if f.lower().endswith(IMAGE_EXT) and not f.startswith(".")
            and not re.search(r"www|\.(com|net|org|to)\b|torrent|yify|yts|rarbg|etrg|eztv|infoid|"
                              r"proof|screens?(hot)?s?\b|tech.?sheet", f, re.I)]
    if not imgs:
        return None
    low = {f.lower(): f for f in imgs}
    for want in [stem.lower() + e for e in IMAGE_EXT] + \
                [b + e for b in ("poster", "folder", "cover", "movie", "front") for e in IMAGE_EXT]:
        if want in low:
            return os.path.join(d, low[want])
    if n_videos > 3:                  # a collection folder: its pictures aren't this movie's
        return None
    best, size = None, 0
    for f in imgs:
        if re.search(r"screen|sample|thumb|banner|logo", f, re.I):
            continue
        try:
            sz = os.path.getsize(os.path.join(d, f))
        except OSError:
            continue
        if 5000 < sz < 15_000_000 and sz > size:
            best, size = f, sz
    return os.path.join(d, best) if best else None        # role marker in the people index


def read_actor_xml(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    names = re.findall(r"<name>\s*([^<]+?)\s*</name>", text) or \
        re.findall(r"<actor>\s*([^<]+?)\s*</actor>", text)
    return [[n, ""] for n in names]


GENERIC_DIR = re.compile(r"\b(season|series|disc|disk|dvd|volume|vol|cd|part|s)\s*\d+|\bcomplete\b|^video ts$|^\d+$", re.I)


def folder_label(d, root):
    """Folder name to show for videos that share a folder (a series, a collection):
    'ER/er.season.15.complete' -> 'ER › er season 15 complete'."""
    rel = os.path.relpath(d, root)
    if rel == ".":
        return None
    parts = [tidy(re.sub(r"[._]+", " ", x)) for x in rel.split(os.sep)]
    parts = [x for x in parts if x]
    if parts and parts[0].lower() == "browse":       # the top-level " Browse" folder
        parts = parts[1:]
    if not parts:
        return None
    if GENERIC_DIR.search(parts[-1]) and len(parts) > 1:
        return f"{parts[-2]} › {parts[-1]}"
    return parts[-1]


PIECE = re.compile(r"\b(part|pt|cd|disc|disk|dvd|vol|volume|episode|ep|chapter|reel)[ ._-]*\d|"
                   r"\b(part|disc|disk) ?(one|two|three|i{1,3}|iv)\b|"
                   r"\b[Ss]\d{1,2}[ ._-]?[Ee]\d{1,3}\b|\b\d{1,2}x\d{2}\b|VTS_\d|\.title\d", re.I)


PART = re.compile(r"(?<![a-z])(part|pt|cd|disc|disk|vol|volume)[ ._-]*(\d{1,2})(?!\d)", re.I)
PART_NAME = {"part": "Part", "pt": "Part", "cd": "CD", "disc": "Disc", "disk": "Disc",
             "vol": "Vol", "volume": "Vol"}


def with_part(title, stem):
    """Keep 'Part 2' / 'CD 1' / 'Disc 3' that display_title cut off with the junk, so the
    pieces of a long movie can be told apart: 'Pride and Prejudice · Part 2'."""
    m = PART.search(re.sub(r"[._]+", " ", stem))
    if not m:
        return title
    label = "%s %d" % (PART_NAME[m.group(1).lower()], int(m.group(2)))
    if key(label) in key(title):          # already in the real title ("Mockingjay Part 2")
        return title
    return "%s · %s" % (title, label)


EPISODE_PIECE = re.compile(r"\b[Ss]\d{1,2}[ ._-]?[Ee]\d{1,3}\b|\b\d{1,2}x\d{2}\b|VTS_\d|\.title\d|"
                           r"\b(episode|ep|chapter|reel)[ ._-]*\d", re.I)


def merge_copies(items):
    """One row per movie. Copies are merged when they are the same file (same name and
    size) anywhere, or when they have the same title and year and each is the only video
    in its folder (so parts, episodes and DVD pieces are never merged). The biggest copy
    is listed; the others go in m["copies"]."""
    groups, order = {}, []
    stems = collections.Counter((os.path.dirname(m["path"]), os.path.splitext(os.path.basename(m["path"]))[0].lower())
                                for m in items)

    def key_of(m):
        d, base = os.path.split(m["path"])
        stem = os.path.splitext(base)[0]
        # a piece of something longer: a part number we added to the title, or episode/DVD
        # markers in the name. "Mockingjay Part 2" is a title, not a piece.
        piece = " · " in m["title"] or EPISODE_PIECE.search(stem)
        # loose movies (no series folder) or a small folder: same title and year is the same movie
        if m["year"] and not piece and (not m.get("folder") or m.get("_n_in_dir", 1) <= 3):
            return ("title", sort_key(m["title"]), m["year"])
        # in a collection folder: "Dr.No.mkv" and "Dr.No.mp4" side by side are one movie
        if stems[(d, stem.lower())] > 1:
            return ("stem", d, stem.lower())
        return ("file", os.path.basename(m["path"]).lower(), m["size"])

    for m in items:
        k = key_of(m)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(m)
    # an exact copy of a movie that was merged by title joins that group too
    by_file = {}
    for k in order:
        if k[0] == "title":
            for m in groups[k]:
                by_file[(os.path.basename(m["path"]).lower(), m["size"])] = k
    out = []
    for k in order:
        g = groups.get(k)
        if not g:
            continue
        if k[0] == "file" and k[1:] in by_file and by_file[k[1:]] != k:
            groups[by_file[k[1:]]].extend(g)
            groups[k] = None
    for k in order:
        g = groups.get(k)
        if not g:
            continue
        g.sort(key=lambda m: (-m["size"], len(m["path"]), m["path"]))
        top = dict(g[0])
        if not top["cast"]:
            for m in g[1:]:
                if m["cast"]:
                    top["cast"], top["directors"] = m["cast"], m.get("directors", [])
                    break
        if not top.get("image"):
            top["image"] = next((m["image"] for m in g if m.get("image")), None)
        top["copies"] = [{"path": m["path"], "size": m["size"]} for m in g[1:]]
        top.pop("_n_in_dir", None)
        out.append(top)
    return out


def scan(cfg, prev=None):
    """prev: the last scan's items by path. A cast file whose date hasn't changed isn't
    read again (on a cold disk reading ~2,700 small files takes a minute or more)."""
    prev = prev or {}
    items = []
    for root in cfg["folders"]:
        if not os.path.isdir(root):
            log("folder not found:", root)
            continue
        for d, dirs, files in os.walk(root, onerror=lambda e: None):
            dirs[:] = sorted(x for x in dirs if not x.startswith(".")
                             and not any(fnmatch.fnmatch(x.lower(), p) for p in cfg["exclude"]))
            names = set(files)
            folder_cast = []            # old folder-wide actor.xml files are no longer used
            here = []
            for f in files:
                stem, ext = os.path.splitext(f)
                if ext.lower() not in cfg["extensions"] or re.search(r"\bsample\b", f, re.I):
                    continue
                p = os.path.join(d, f)
                # a shortcut (symlink) to a video that is already in a scanned folder
                # would list the same movie twice, so skip it
                if os.path.islink(p) and any(os.path.realpath(p).startswith(os.path.realpath(r) + os.sep)
                                             for r in cfg["folders"]):
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size < cfg["min_size"] and not (is_home_movie(p) and st.st_size > 1024 * 1024):
                    continue                # short clips are samples, except home movies
                at = os.path.join(d, stem + ".actors.txt")
                has_at = stem + ".actors.txt" in names
                cast, directors, cast_mtime, tmdb, tmdb_year = folder_cast, [], None, None, None
                if has_at:
                    try:
                        cast_mtime = os.stat(at).st_mtime_ns
                    except OSError:
                        cast_mtime = None
                    old = prev.get(p)
                    if old and cast_mtime and old.get("cast_mtime") == cast_mtime and "tmdb_year" in old:
                        cast, directors = old.get("cast", []), old.get("directors", [])
                        tmdb, tmdb_year = old["tmdb"], old["tmdb_year"]
                    else:
                        cast, directors = read_actors_txt(at), read_directors(at)
                        tmdb, tmdb_year = read_tmdb_id(at)
                title, year = display_title(stem)
                title = with_part(title, stem)
                if HOME_DATE.search(stem) and is_home_movie(p):
                    title, year = stem, None
                if year is None:            # "A Christmas Story (1983)/A Christmas Story.mp4"
                    ft, fy = display_title(os.path.basename(d))
                    if fy and key(title).startswith(key(ft)):
                        year = fy
                if year is None and tmdb_year and not is_home_movie(p):
                    year = tmdb_year            # no year in the file or folder name; TMDb's
                here.append({"path": p, "title": title, "year": year, "size": st.st_size,
                             "cast": cast, "directors": directors, "cast_mtime": cast_mtime,
                             "tmdb": tmdb, "tmdb_year": tmdb_year,
                             "root": root,
                             "added": int(st.st_mtime)})
            label = folder_label(d, root) if len(here) > 1 else None
            for m in here:
                m["folder"] = label
                m["_n_in_dir"] = len(here)
                m["image"] = pick_image(d, files, os.path.splitext(os.path.basename(m["path"]))[0],
                                        len(here))
            items += here
    items = merge_copies(items)
    items.sort(key=lambda m: (sort_key(m["title"]), m["year"] or 0, m["path"]))
    return items


# --- series: episodes of a season, lectures of a course... shown as one entry to open
SEASON_DIR = re.compile(r"\b(?:season|series)\W*(\d{1,2})\b|\bS(\d{1,2})\b", re.I)
SHOW_EPISODE = re.compile(r"^(.*?)\s*\bS(\d{1,2}) ?[Ex](\d{1,3})\b", re.I)     # "Lie To Me S01E02", "S01x02 Title"
SHOW_PAIR = re.compile(r"^(.*[A-Za-z].*?) (\d{2})-(\d{2})\b")                 # "All in the Family 01-02 - Title"
NUMBERED = re.compile(r"^(?:(?:lecture|lesson|episode|ep|part|chapter|class) ?)?\d{1,3}\b(?!-\d)", re.I)


def natural(s):
    """Sort form in which 'Part 2' comes before 'Part 10'."""
    return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.findall(r"\d+|\D+", key(s))]


def series_dir(path):
    """(name, season or None) from the folder a video is in: '.../ER/Season 01' -> ('ER', 1)."""
    d = os.path.dirname(path)
    season = None
    for part in (os.path.basename(d), os.path.basename(os.path.dirname(d))):
        s = re.sub(r"[._]+", " ", part)
        m = SEASON_DIR.search(s)
        if m:
            season = season if season is not None else int(m.group(1) or m.group(2))
            s = s[:m.start()]
        s = tidy(s)
        j = JUNK.search(s)
        s = tidy(s[:j.start()] if j and j.start() > 0 else s)
        s = tidy(re.sub(r"\bcomplete$", "", s, flags=re.I))
        s = re.sub(r"^TTC\b\W*", "Lectures - ", s)
        if key(s):
            return s, season
    return "", season


def find_series(items):
    """[{"name", "items": [indexes, in episode order]}] for the videos that belong together.
    Movie collections (Rocky, James Bond) have years in them and are left as single movies."""
    groups, dirs = {}, collections.defaultdict(list)

    def add(i, name, season):
        name = string.capwords(name) if name.islower() else name
        label = f"{name} S{season:02d}" if season is not None else name
        groups.setdefault(key(label), []).append((i, label))

    for i, m in enumerate(items):
        path, title = m["path"], m["title"]
        if is_home_movie(path) or os.path.basename(os.path.dirname(path)).upper() == "VIDEO_TS":
            continue
        e = SHOW_EPISODE.match(title) or SHOW_PAIR.match(title)
        if e:
            name = tidy(e.group(1)) or series_dir(path)[0]
            if name:
                add(i, name, int(e.group(2)))
                continue
        dirs[os.path.dirname(path)].append(i)
    for d, ids in dirs.items():
        if len(ids) < 3:
            continue
        name, season = series_dir(items[ids[0]]["path"])
        most = 0.8 * len(ids)
        if name and season is not None and SEASON_DIR.search(re.sub(r"[._]+", " ", os.path.basename(d))):
            for i in ids:                                   # a "Season 2" folder
                add(i, name, season)
            continue
        numbered = [i for i in ids if NUMBERED.match(items[i]["title"])]
        if name and len(numbered) >= most and sum(1 for i in ids if items[i]["year"]) < len(ids) / 2:
            if not name.startswith("Lectures") and re.match(r"lecture", items[numbered[0]]["title"], re.I):
                name = "Lectures - " + name
            for i in ids:                                   # "Lecture01 ...", "Part 1 - ..."
                add(i, name, None)
            continue
        starts = collections.defaultdict(list)              # "Modern Marvels - Title"
        for i in ids:
            a, dash, _ = items[i]["title"].partition(" - ")
            if dash and re.match(r"[A-Za-z]", a):
                starts[key(a)].append((i, tidy(a)))
        best = max(starts.values(), key=len, default=[])
        if len(best) >= max(5, most):
            for i, a in best:
                add(i, a, None)
    out = []
    for g in groups.values():
        if len(g) < 2:
            continue
        names = collections.Counter(label for _i, label in g)
        name = max(names, key=lambda n: (names[n], sum(c.isupper() for c in n)))
        out.append({"name": name, "items": sorted((i for i, _l in g),
                                                  key=lambda i: (natural(items[i]["title"]), items[i]["path"]))})
    return out


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


MEDIA_CACHE = os.path.expanduser("~/.cache/popcorn-pi/media.json")
FRAMES = os.path.expanduser("~/.cache/popcorn-pi/frames")      # pictures for videos with no poster
FRAME_AT = 5                                                   # seconds into the video


def frame_path(video, size):
    return os.path.join(FRAMES, hashlib.sha1(f"{video}|{size}".encode()).hexdigest() + ".jpg")


def grab_frame(video, out, at=FRAME_AT):
    """A picture from `at` seconds into the video (the first frame if it's shorter)."""
    os.makedirs(FRAMES, exist_ok=True)
    tmp = out + ".tmp.jpg"
    for at in (round(at, 2), 0):
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", video, "-frames:v", "1",
                            "-vf", "scale=640:-2", "-y", tmp], capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return False
        if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return True
    return False


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


# ------------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS movies (
    path         TEXT PRIMARY KEY,
    last_watched INTEGER,            -- unix time the movie was last started
    watch_count  INTEGER NOT NULL DEFAULT 0,
    resume_pos   INTEGER,            -- seconds; NULL = nothing to resume
    length       INTEGER,            -- seconds
    pos_updated  INTEGER
);
CREATE TABLE IF NOT EXISTS watches (  -- one row each time a movie is played
    id        INTEGER PRIMARY KEY,
    path      TEXT NOT NULL,
    started   INTEGER NOT NULL,
    ended     INTEGER,
    start_pos INTEGER,
    end_pos   INTEGER,
    length    INTEGER,
    finished  INTEGER                -- 1 = watched to the end (credits)
);
CREATE INDEX IF NOT EXISTS watches_path ON watches(path);
CREATE TABLE IF NOT EXISTS ratings (  -- each person's 1-5 stars for a movie
    user    TEXT NOT NULL,
    path    TEXT NOT NULL,
    stars   INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
    updated INTEGER,
    PRIMARY KEY (user, path)
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class Store:
    """Watch history and resume positions in SQLite (~/.local/share/popcorn-pi/popcorn.db)."""

    def __init__(self, path=DB):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.executescript(SCHEMA)
        self.migrate()

    def migrate(self):
        """One-time import of the older history.json / positions.json files."""
        if self.db.execute("SELECT count(*) FROM movies").fetchone()[0]:
            return
        hist, pos = load_json(HISTORY, []), load_json(POSITIONS, {})
        if not hist and not pos:
            return
        base = int(os.path.getmtime(HISTORY)) if os.path.exists(HISTORY) else int(time.time())
        for i, path in enumerate(hist):
            self.db.execute("INSERT OR IGNORE INTO movies(path, last_watched, watch_count) "
                            "VALUES (?, ?, 1)", (path, base - i))
        for path, v in pos.items():
            self.db.execute("INSERT INTO movies(path, last_watched, watch_count) VALUES (?, ?, 1) "
                            "ON CONFLICT(path) DO NOTHING", (path, v.get("t")))
            self.db.execute("UPDATE movies SET resume_pos=?, length=?, pos_updated=? WHERE path=?",
                            (v["pos"], v["length"], v.get("t"), path))
        log("imported", len(hist), "history entries and", len(pos), "positions into", DB)

    def positions(self):
        return {p: {"pos": pos, "length": ln, "t": t} for p, pos, ln, t in self.db.execute(
            "SELECT path, resume_pos, length, pos_updated FROM movies WHERE resume_pos IS NOT NULL")}

    def history(self, n=30):
        return [r[0] for r in self.db.execute(
            "SELECT path FROM movies WHERE last_watched IS NOT NULL "
            "ORDER BY last_watched DESC LIMIT ?", (n,))]

    def info(self):
        return {p: (t, c) for p, t, c in self.db.execute(
            "SELECT path, last_watched, watch_count FROM movies WHERE last_watched IS NOT NULL")}

    def start_watch(self, path, start_pos):
        now = int(time.time())
        self.db.execute("INSERT INTO movies(path, last_watched, watch_count) VALUES (?, ?, 1) "
                        "ON CONFLICT(path) DO UPDATE SET last_watched=excluded.last_watched, "
                        "watch_count=watch_count+1", (path, now))
        return self.db.execute("INSERT INTO watches(path, started, start_pos) VALUES (?, ?, ?)",
                               (path, now, int(start_pos or 0))).lastrowid

    def set_position(self, path, pos, length):
        self.db.execute("UPDATE movies SET resume_pos=?, length=?, pos_updated=? WHERE path=?",
                        (None if pos is None else int(pos), int(length) if length else None,
                         int(time.time()), path))

    def ratings(self, user):
        return dict(self.db.execute("SELECT path, stars FROM ratings WHERE user=?", (user,)))

    def set_rating(self, user, path, stars):
        if stars:
            self.db.execute("INSERT INTO ratings(user, path, stars, updated) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(user, path) DO UPDATE SET stars=excluded.stars, "
                            "updated=excluded.updated", (user, path, int(stars), int(time.time())))
        else:
            self.db.execute("DELETE FROM ratings WHERE user=? AND path=?", (user, path))

    def setting(self, k, default=None):
        r = self.db.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
        return r[0] if r else default

    def set_setting(self, k, v):
        self.db.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))

    def end_watch(self, watch_id, pos, length, done):
        self.db.execute("UPDATE watches SET ended=?, end_pos=?, length=?, finished=? WHERE id=?",
                        (int(time.time()), None if pos is None else int(pos),
                         int(length) if length else None, int(done), watch_id))


def day(t):
    lt, now = time.localtime(t), time.localtime()
    return time.strftime("%b %-d" + (", %Y" if lt.tm_year != now.tm_year else ""), lt)


def when(t):
    lt, now = time.localtime(t), time.localtime()
    day = ("today" if lt[:3] == now[:3] else
           time.strftime("%a %b %-d" + (", %Y" if lt.tm_year != now.tm_year else ""), lt))
    return f"{day}, {time.strftime('%-I:%M %p', lt).lower()}"


WATCHED_DAYS = 30       # a video played in the last this many days gets a green tick in the lists


# --------------------------------------------------------- single instance
def send(cmd, timeout=2.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCK)
        s.sendall((cmd + "\n").encode())
        return s.recv(256).decode().strip()
    finally:
        s.close()


# ===================================================================== GUI
import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402


def hms(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def finished(pos, length):
    """Close enough to the end (into the credits) to count as watched. A feature film
    gets its last 4 min (or 4%); a short home video only its last 5% (at least 10 s)."""
    return length - pos < min(max(240, 0.04 * length), max(10, 0.05 * length))


def resume_from(length):
    """How far in a stop must be to keep as a resume point: a minute, less for short videos."""
    return min(60, max(10, 0.1 * (length or 0)))

KEY_ROWS = ["ABCDEF", "GHIJKL", "MNOPQR", "STUVWX", "YZ0123", "456789"]
COLS = 6

CSS = """
window, .pp {{ background-color: #101014; color: #eeeeee; }}
* {{ font-size: {base}px; }}
button {{ background-image: none; background-color: #26262e; color: #eeeeee;
         border: 3px solid #3a3a46; border-radius: 10px; padding: 4px 10px; box-shadow: none; }}
button label {{ color: #eeeeee; }}
button:hover {{ background-color: #34343f; }}
button:focus {{ background-color: #f5c518; border-color: #ffffff; }}
button:focus label {{ color: #111111; }}
button.mode-on {{ border-color: #f5c518; }}
button.key {{ font-size: {key}px; min-width: {keyw}px; min-height: {keyh}px; }}
button.key label {{ font-size: {key}px; font-weight: bold; }}
button.cast {{ padding: 6px 10px; }}
treeview.view {{ background-color: #17171d; color: #eeeeee; }}
treeview.view:selected {{ background-color: #3a3a46; color: #ffffff; }}
treeview.view:selected:focus {{ background-color: #f5c518; color: #111111; }}
.query {{ font-size: {query}px; font-weight: bold; color: #ffffff; }}
.brand {{ font-size: {query}px; font-weight: bold; color: #f5c518; }}
.dim {{ color: #a0a0aa; }}
.ask {{ background-color: #1d1d25; border: 3px solid #f5c518; border-radius: 16px; padding: 30px; }}
.dtitle {{ font-size: {dtitle}px; font-weight: bold; }}
"""


class PopcornPi:
    def __init__(self, start_hidden=False):
        self.cfg = load_config()
        self.items = load_json(LIBRARY_CACHE, [])
        self.filmo = load_filmographies()
        self.rt = load_scores()
        GLib.timeout_add_seconds(900, self.reload_scores)       # new scores arrive all day
        self.db = Store()
        self.history = self.db.history()
        self.positions = self.db.positions()
        self.watched = self.db.info()
        self.watch_id = None
        self.user = self.db.setting("user")                  # None = Everyone
        if self.user not in self.cfg["people"]:
            self.user = None
        self.ratings = self.db.ratings(self.user) if self.user else {}
        self.rate_idx = None                                  # movie the rating prompt is about
        self.renaming = None                                  # path of the home movie being renamed
        self.deleting = None                                  # path of the video being deleted
        self.pin_fails, self.pin_locked_until = 0, 0.0
        self.media = load_json(MEDIA_CACHE, {})               # path -> [size, length, subtitle tracks]
        self.media_busy = set()
        self.shift = 0                                        # 0 off, 1 next letter, 2 caps lock
        self.qpos, self._qref = None, None                    # cursor in the search text (None: end)
        self.shelf = None                                     # which list the button picked
        self._bus = None
        self.player_bus = None
        self.playing_path = None
        self.cur_pos = None
        self.pos_saved_t = 0.0
        self.ask_idx = None
        self.queue = []              # shuffle play: movies still to come
        self.queue_name = None
        self.index_actors()
        self.mode = "title"          # or "actor"
        self.query = ""
        self.sel_actor = None        # actor key while showing that actor's movies
        self.sel_series = None       # series key while its episodes are listed
        self.saved_query = ""
        self.nav_stack = []          # where Back returns to after opening an actor
        self.yt_button = None        # (button, path) of the YouTube upload button shown
        GLib.timeout_add_seconds(3, self.yt_tick)
        self.rows = []               # what each list row is: ("movie", idx, extra) / ("actor", key, None)
        self.player = None
        self.visible = False
        self.scanning = False
        self.last_kb = None
        self.move_t, self.move_n = 0.0, 0
        self.build()
        self.start_server()
        self.refresh()
        if not start_hidden:
            self.show_menu()
        self.rescan()

    # ------------------------------------------------------------- data
    def prefer_watched_copy(self):
        """If you watched one of the copies of a movie, that copy is the one listed (so
        resume and 'watched' carry on with it)."""
        for m in self.items:
            if not m.get("copies"):
                continue
            paths = [m["path"]] + [c["path"] for c in m["copies"]]
            def score(p):
                sp = self.positions.get(p)
                w = self.watched.get(p)
                return (1 if sp else 0, (sp or {}).get("t") or 0, w[0] if w and w[0] else 0)
            best = max(paths, key=score)
            if best != m["path"] and score(best) > score(m["path"]):
                sizes = {m["path"]: m["size"], **{c["path"]: c["size"] for c in m["copies"]}}
                m["copies"] = [{"path": p, "size": sizes[p]} for p in paths if p != best]
                m["path"], m["size"] = best, sizes[best]

    def index_series(self):
        """self.series: {key: series}; self.main_rows: the full list, a series as one row."""
        self.series, self.series_of = {}, {}
        for s in find_series(self.items):
            k = key(s["name"])
            # "lie to me season 1" finds it as well as "lie to me s01"
            s["_key"] = f" {k} " + re.sub(r"\bs(\d\d)$", lambda m: f"season {int(m.group(1))}", k) + " "
            s["image"] = next((self.items[i]["image"] for i in s["items"] if self.items[i].get("image")), None)
            self.series[k] = s
            for i in s["items"]:
                self.series_of[i] = k
        rows = [(sort_key(s["name"]), 0, ("series", k, None)) for k, s in self.series.items()]
        rows += [(sort_key(m["title"]), m["year"] or 0, ("movie", i, None))
                 for i, m in enumerate(self.items) if i not in self.series_of]
        self.main_rows = [r for *_x, r in sorted(rows, key=lambda r: r[:2])]
        if self.__dict__.get("sel_series") not in self.series:
            self.sel_series = None

    def search_rows(self, hit_movie, hit_name):
        """Matches for a title search: the series when its name (or every episode) matches,
        otherwise just the episodes that do."""
        rows = []
        for r in self.main_rows:
            if r[0] == "movie":
                if hit_movie(self.items[r[1]]):
                    rows.append(r)
                continue
            s = self.series[r[1]]
            hits = [i for i in s["items"] if hit_movie(self.items[i])]
            if hit_name(s) or len(hits) == len(s["items"]):
                rows.append(r)
            else:
                rows += [("movie", i, None) for i in hits]
        return rows

    def open_series(self, k):
        self.nav_stack = (self.nav_stack + [self.snapshot()])[-20:]
        self.sel_series = k
        self.refresh()
        self.tree.grab_focus()

    def index_actors(self):
        self.prefer_watched_copy()
        self.index_series()
        self.actors = {}
        for i, m in enumerate(self.items):
            m["_key"] = " " + key(m["title"] + " " + str(m["year"] or "") + " "
                                  + (m.get("folder") or "")) + " "
            roles = {}                       # person -> what they did in this movie
            for name in m.get("directors") or []:
                k = key(name)
                if k and k not in roles:
                    roles[k] = [name, True, ""]
            for name, char in m["cast"]:
                k = key(name)
                if not k:
                    continue
                if k in roles:
                    if roles[k][1] and not roles[k][2]:
                        roles[k][2] = char           # directed and acted in it
                    continue
                roles[k] = [name, False, char]
            for k, (name, directed, char) in roles.items():
                a = self.actors.setdefault(k, {"name": name, "movies": [], "other": []})
                a["movies"].append((i, (DIRECTOR + ("|" + char if char else "")) if directed else char))
        self.actor_keys = sorted(self.actors)
        self.index_other_films()

    def index_other_films(self):
        """Each person's films that aren't in the library, from find_actors --filmographies:
        [(title, year, character, id), ...], newest first. A film they directed has
        DIRECTOR (plus "|character" if they also acted in it) as its character."""
        movies, people = self.filmo.get("movies", {}), self.filmo.get("people", {})
        lib_ids = {m["tmdb"] for m in self.items if m.get("tmdb")}
        lib_titles = {(sort_key(m["title"]), m["year"]) for m in self.items}
        pid_of = {}                          # actor key -> TMDb person id
        for mid in lib_ids:
            mv = movies.get(mid, {})
            for pid, name in mv.get("people", []) + mv.get("directors", []):
                pid_of.setdefault(key(name), str(pid))
        try:
            have = set(os.listdir(ACTOR_PHOTOS))
        except OSError:
            have = set()
        for k, a in self.actors.items():
            pid = pid_of.get(k)
            a["photo"] = os.path.join(ACTOR_PHOTOS, pid + ".jpg") if pid and pid + ".jpg" in have else None
            p = people.get(pid, {})
            acted = {str(fid): (t, y, ch) for fid, t, y, ch in p.get("films", [])
                     if not NOT_A_ROLE.search(ch or "")}
            films = []
            for fid, t, y in p.get("directed", []):
                ch = acted.pop(str(fid), (0, 0, ""))[2]
                films.append((t, y, DIRECTOR + ("|" + ch if ch else ""), str(fid)))
            films += [(t, y, ch, fid) for fid, (t, y, ch) in acted.items()]
            films.sort(key=lambda x: -(x[1] or 0))
            a["other"] = [x for x in films if x[3] not in lib_ids
                          and (sort_key(x[0]), x[1]) not in lib_titles]

    def reload_scores(self):
        def work():
            rt = load_scores()
            GLib.idle_add(self.scores_loaded, rt)
        threading.Thread(target=work, daemon=True).start()
        return True

    def scores_loaded(self, rt):
        if rt != self.rt:
            self.rt = rt
            if not self.renaming and not self.deleting:
                self.refresh(keep_cursor=True)
        return False

    def rt_of(self, m):
        return self.rt.get(str(m.get("tmdb"))) if m.get("tmdb") else None

    def rescan(self, *_):
        if self.scanning:
            return
        self.scanning = True
        self.cfg = load_config()
        self.status.set_text("Scanning for movies…")
        cfg = dict(self.cfg)
        prev = {m["path"]: m for m in self.items}

        def work():
            try:
                items = scan(cfg, prev)
            except Exception as e:  # never take the menu down over a scan problem
                log("scan failed:", e)
                items = None
            filmo = load_filmographies()
            GLib.idle_add(self.scan_done, items, filmo)

        threading.Thread(target=work, daemon=True).start()

    def scan_done(self, items, filmo=None):
        self.scanning = False
        if filmo is not None:
            self.filmo = filmo
        if items is None and filmo is not None:
            self.index_other_films()
            self.refresh(keep_cursor=True)
        if items is not None:
            self.items = items
            save_json(LIBRARY_CACHE, [{k: v for k, v in m.items() if not k.startswith("_")}
                                      for m in items])
            self.index_actors()
            if self.sel_actor and self.sel_actor not in self.actors:
                self.sel_actor = None
            self.refresh(keep_cursor=True)
        return False

    # ------------------------------------------------------------- window
    def build(self):
        base = int(22 * self.cfg["font_scale"])
        css = CSS.format(base=base, key=int(base * 1.35), keyw=int(base * 3.0),
                         keyh=int(base * 2.6), query=int(base * 1.5), dtitle=int(base * 1.3))
        prov = Gtk.CssProvider()
        prov.load_from_data(css.encode())
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.set_property("gtk-application-prefer-dark-theme", True)

        self.win = Gtk.Window(title=APP)
        self.win.get_style_context().add_class("pp")
        self.win.set_default_size(1920, 1080)
        self.win.connect("delete-event", lambda *a: (self.hide_menu(), True)[1])
        self.win.connect("key-press-event", self.on_key)
        self.win.set_property("focus-visible", True)
        # no mouse pointer over the menu; it comes back while a real mouse moves (VNC)
        self.cursor_timer = None
        self.win.add_events(Gdk.EventMask.POINTER_MOTION_MASK)
        self.win.connect("realize", lambda *_a: self.hide_cursor())
        self.win.connect("motion-notify-event", self.on_motion)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=18)
        self.win.add(outer)

        # top bar: brand, mode toggles, query, rescan, exit
        top = Gtk.Box(spacing=12)
        outer.pack_start(top, False, False, 0)
        brand = Gtk.Label(label=APP)
        brand.get_style_context().add_class("brand")
        top.pack_start(brand, False, False, 6)
        self.btn_title = self.button("Title", lambda *_: self.set_mode("title"))
        self.btn_actor = self.button("Actor", lambda *_: self.set_mode("actor"))
        top.pack_start(self.btn_title, False, False, 0)
        top.pack_start(self.btn_actor, False, False, 0)
        self.qlabel = Gtk.Label(xalign=0)
        self.qlabel.get_style_context().add_class("query")
        self.qlabel.set_ellipsize(Pango.EllipsizeMode.START)
        top.pack_start(self.qlabel, True, True, 12)
        self.btn_rescan = self.button("Rescan", self.rescan)
        self.btn_reload = self.button("Restart", lambda *_: self.restart())
        self.btn_exit = self.button("Exit to desktop", lambda *_: self.hide_menu())
        self.btn_user = self.button(self.user_label(), lambda *_: self.next_user())
        self.btn_user.set_no_show_all(not self.cfg["people"])    # nobody set up: no Who button
        top.pack_end(self.btn_exit, False, False, 0)
        top.pack_end(self.btn_reload, False, False, 0)
        top.pack_end(self.btn_rescan, False, False, 0)
        top.pack_end(self.btn_user, False, False, 0)
        self.top_buttons = [self.btn_title, self.btn_actor] + ([self.btn_user] if self.cfg["people"] else []) \
            + [self.btn_rescan, self.btn_reload, self.btn_exit]

        body = Gtk.Box(spacing=18)
        overlay = Gtk.Overlay()
        overlay.add(body)
        outer.pack_start(overlay, True, True, 0)

        # "resume or start over?" box, shown over everything when needed
        self.ask_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                               halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.ask_box.get_style_context().add_class("ask")
        self.ask_label = Gtk.Label(justify=Gtk.Justification.CENTER, wrap=True, max_width_chars=40)
        self.ask_label.get_style_context().add_class("dtitle")
        self.ask_box.pack_start(self.ask_label, False, False, 0)
        abtns = Gtk.Box(spacing=18, halign=Gtk.Align.CENTER)
        self.btn_resume = self.button("Resume", lambda *_: self.answer(True), "key")
        self.btn_restart = self.button("Start from the beginning", lambda *_: self.answer(False), "key")
        abtns.pack_start(self.btn_resume, False, False, 0)
        abtns.pack_start(self.btn_restart, False, False, 0)
        self.ask_box.pack_start(abtns, False, False, 0)
        hint2 = Gtk.Label(label="Back: cancel")
        hint2.get_style_context().add_class("dim")
        self.ask_box.pack_start(hint2, False, False, 0)
        self.ask_box.show_all()
        self.ask_box.set_no_show_all(True)
        self.ask_box.hide()
        overlay.add_overlay(self.ask_box)
        self.ask_buttons = [self.btn_resume, self.btn_restart]

        self.rate_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                                halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.rate_box.get_style_context().add_class("ask")
        self.rate_label = Gtk.Label(justify=Gtk.Justification.CENTER, wrap=True, max_width_chars=40)
        self.rate_label.get_style_context().add_class("dtitle")
        self.rate_box.pack_start(self.rate_label, False, False, 0)
        rbtns = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        self.rate_buttons = []
        for n in range(1, 6):
            b = self.button(STAR * n, lambda _b, n=n: self.answer_rating(n), "key")
            rbtns.pack_start(b, False, False, 0)
            self.rate_buttons.append(b)
        b = self.button("Skip", lambda *_: self.answer_rating(None), "key")
        rbtns.pack_start(b, False, False, 0)
        self.rate_buttons.append(b)
        self.rate_box.pack_start(rbtns, False, False, 0)
        hint3 = Gtk.Label(label="←/→ choose · OK: save · Back: skip")
        hint3.get_style_context().add_class("dim")
        self.rate_box.pack_start(hint3, False, False, 0)
        self.rate_box.show_all()
        self.rate_box.set_no_show_all(True)
        self.rate_box.hide()
        overlay.add_overlay(self.rate_box)

        # on-screen keyboard
        grid = Gtk.Grid(row_spacing=8, column_spacing=8, valign=Gtk.Align.START)
        self.kb_cells = []
        self.kb_pos = {}
        for r, row in enumerate(KEY_ROWS):
            cells = []
            for c, ch in enumerate(row):
                b = self.button(ch, lambda _b, ch=ch: self.type_char(ch.lower()), "key")
                grid.attach(b, c, r, 1, 1)
                cells.append(b)
            self.kb_cells.append(cells)
        sym = []
        for ch in ("-", "_", "&"):
            b = self.button(ch, lambda _b, ch=ch: self.type_char(ch), "key")
            grid.attach(b, len(sym), len(KEY_ROWS), 2, 1)
            sym += [b] * 2
        self.kb_cells.append(sym)
        last = []
        for label, fn, w in (("^", lambda *_: self.type_char("^"), 1),
                             ("Space", lambda *_: self.type_char(" "), 2),
                             ("⌫", lambda *_: self.delete_char(), 1),
                             ("Clear", lambda *_: self.clear_query(), 2)):
            b = self.button(label, fn, "key")
            grid.attach(b, len(last), len(KEY_ROWS) + 1, w, 1)
            last += [b] * w
        self.kb_cells.append(last)
        edit = []
        self.btn_shift = self.button(SHIFT_LABELS[0], lambda *_: self.press_shift(), "key")
        for b, w in ((self.btn_shift, 2),
                     (self.button("◀", lambda *_: self.move_cursor(-1), "key"), 2),
                     (self.button("▶", lambda *_: self.move_cursor(1), "key"), 2)):
            grid.attach(b, len(edit), len(KEY_ROWS) + 2, w, 1)
            edit += [b] * w
        self.kb_cells.append(edit)
        self.btn_dated = self.button(self.shelf_label(), lambda *_: self.shelf_ok(), "key")
        self.btn_dated.set_margin_top(10)
        grid.attach(self.btn_dated, 0, len(KEY_ROWS) + 3, COLS, 1)
        self.kb_cells.append([self.btn_dated] * COLS)
        for r, cells in enumerate(self.kb_cells):
            for c, b in enumerate(cells):
                self.kb_pos.setdefault(b, (r, c))
        hint = Gtk.Label(label="OK: type or play\nBack: delete / go back\n→ from keys: the list\n"
                               "^ first: names that start with it\n"
                               "⇧ once: a capital · twice: CAPS · 3×: off",
                         xalign=0, margin_top=14)
        hint.get_style_context().add_class("dim")
        kbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        kbox.pack_start(grid, False, False, 0)
        kbox.pack_start(hint, False, False, 0)
        self.status = Gtk.Label(xalign=0, margin_top=10)
        self.status.get_style_context().add_class("dim")
        self.status.set_line_wrap(True)
        kbox.pack_start(self.status, False, False, 0)
        body.pack_start(kbox, False, False, 0)

        # results list
        self.store = Gtk.ListStore(str)
        self.tree = Gtk.TreeView(model=self.store, headers_visible=False, enable_search=False)
        cell = Gtk.CellRendererText(ypad=int(base * 0.35), xpad=10,
                                    ellipsize=Pango.EllipsizeMode.END)
        self.tree.append_column(Gtk.TreeViewColumn("", cell, markup=0))
        self.tree.connect("cursor-changed", lambda *_: self.update_details())
        self.tree.connect("row-activated", lambda *_: self.activate_row())
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.add(self.tree)
        self.list_sw = sw
        body.pack_start(sw, True, True, 0)

        # details panel
        dbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        dbox.set_size_request(int(base * 20), -1)
        dbox.set_hexpand(False)
        dchars = 34
        self.d_title = Gtk.Label(xalign=0, wrap=True, max_width_chars=dchars)
        self.d_title.get_style_context().add_class("dtitle")
        self.d_info = Gtk.Label(xalign=0, wrap=True, max_width_chars=dchars)
        self.d_info.get_style_context().add_class("dim")
        self.d_info.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.cast_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.d_image = Gtk.Image(halign=Gtk.Align.START)
        self.img_w = int(base * 20) - 16
        mon = Gdk.Display.get_default().get_monitor(0) if Gdk.Display.get_default() else None
        self.img_h = int(mon.get_geometry().height * 0.40) if mon else 420
        self.img_want = None
        self.img_cache = {}
        dbox.pack_start(self.d_image, False, False, 0)
        dbox.pack_start(self.d_title, False, False, 0)
        dbox.pack_start(self.d_info, False, False, 0)
        dsw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        dsw.add(self.cast_box)
        self.cast_box.set_focus_vadjustment(dsw.get_vadjustment())   # scroll to the highlighted button
        dbox.pack_start(dsw, True, True, 0)
        body.pack_start(dbox, False, False, 0)
        self.cast_buttons = []

        outer.show_all()

    def button(self, label, fn, cls=None):
        b = Gtk.Button(label=label)
        b.set_can_focus(True)
        b.connect("clicked", fn)
        if cls:
            b.get_style_context().add_class(cls)
        return b

    def show_menu(self):
        if self.player is not None:
            return
        self.win.show()
        self.win.fullscreen()
        self.win.present()
        self.visible = True
        self.shown_at = time.monotonic()
        self.hide_cursor()
        if self.region(self.win.get_focus()) is None or not getattr(self, "_shown", False):
            self._shown = True
            self.focus_kb()

    def hide_cursor(self, *_a):
        self.cursor_timer = None
        gw = self.win.get_window()
        if gw is not None:
            gw.set_cursor(Gdk.Cursor.new_for_display(gw.get_display(), Gdk.CursorType.BLANK_CURSOR))
        return False

    def on_motion(self, _w, _ev):
        gw = self.win.get_window()
        if gw is None or time.monotonic() - getattr(self, "shown_at", 0) < 1.5:
            return False                                # the menu just appeared under it
        if self.cursor_timer is None:
            gw.set_cursor(None)                         # the normal pointer
        else:
            GLib.source_remove(self.cursor_timer)
        self.cursor_timer = GLib.timeout_add_seconds(3, self.hide_cursor)
        return False

    def hide_menu(self):
        self.win.hide()
        self.visible = False

    # ------------------------------------------------------------- list
    def esc(self, s):
        return GLib.markup_escape_text(s)

    def last_watched(self, m):
        """When the video (any of its copies) was last played, 0 if never."""
        return max((self.watched.get(p, (0,))[0] or 0)
                   for p in [m["path"]] + [c["path"] for c in m.get("copies") or []])

    def watched_mark(self, t):
        """'✓ watched today' to go after a title, or '' if that's not recent."""
        if not t or time.time() - t > WATCHED_DAYS * 86400:
            return ""
        d = time.localtime(t)[:3]                  # the time of day is in the details panel
        label = ("today" if d == time.localtime()[:3] else
                 "yesterday" if d == time.localtime(time.time() - 86400)[:3] else day(t))
        return f"   <span foreground='#7ddc7d'>✓ watched {label}</span>"

    def movie_markup(self, m, extra=None, tag=None):
        t = self.esc(m["title"]) + (f" ({m['year']})" if m["year"] else "")
        notes = []
        if m.get("folder") and not self.sel_series:
            notes.append(self.esc(m["folder"]))
        if extra:
            notes.append(self.esc(extra))
        sp = self.positions.get(m["path"])
        if sp:
            notes.append(f"resume at {hms(sp['pos'])}")
        seen = self.last_watched(m)
        mark = self.watched_mark(seen)
        if seen and not mark and (tag == "recent" or self.shelf == "recent"):
            notes.append("watched " + when(seen))
        if tag == "new" and m.get("added"):
            notes.append("added " + day(m["added"]))
        n = self.stars(m) if self.user else 0
        rt = None if n else self.rt_of(m)
        if n:
            notes.insert(0, f"<span foreground='#f5c518'>{STAR * n}</span>")
        elif rt is not None:
            notes.insert(0, f"<span foreground='{RT_COLOR}'>{rt_stars(rt)}</span>")
        prefix = {"recent": "▶ ", "new": "<span foreground='#f5c518'><b>NEW</b></span>  "}.get(tag, "")
        return f"{prefix}<b>{t}</b>{mark}" + (f"   <span foreground='#a0a0aa'>{'  ·  '.join(notes)}</span>"
                                         if notes else "")

    def refresh(self, keep_cursor=False):
        old = self.current_row() if keep_cursor else None
        rows = []
        anchored = self.query.startswith("^")      # ^ = must start with what follows
        if self.deleting:
            rows = [("delyes", self.deleting, None), ("delno", self.deleting, None)]
            self.qlabel.set_text("PIN to delete: " + "●" * len(self.query) + "○" * (4 - len(self.query)))
            self.status.set_text("Type the 4-digit PIN · → then OK on Delete")
        elif self.renaming:
            new = home_name(self.query, self.renaming)
            rows = ([("save", self.renaming, new)] if new else []) + [("cancel", self.renaming, None)]
            self.qlabel.set_text(self.qshow("Rename to: "))
            self.status.set_text("Type the new name · → then OK on Save")
        elif self.mode == "title" and self.sel_series:
            s = self.series[self.sel_series]
            rows = [("movie", i, None) for i in s["items"]]
            self.qlabel.set_text(s["name"])
            self.status.set_text(f"{len(rows)} videos · Back: all titles")
        elif self.mode == "title":
            toks = key(self.query.lstrip("^")).split()
            if self.shelf:
                pats = [(" " + t) if len(t) <= 2 else t for t in toks]
                start = " ".join(toks)
                rows = [("movie", i, None) for i in self.shelf_items()
                        if (key(self.items[i]["title"]).startswith(start) if anchored
                            else all(t in self.items[i]["_key"] for t in pats))]
            elif not toks:
                pos = {m["path"]: i for i, m in enumerate(self.items)}
                for i, m in enumerate(self.items):
                    for c in m.get("copies") or []:
                        pos.setdefault(c["path"], i)
                cutoff = time.time() - self.cfg["new_days"] * 86400
                new, per_dir, new_series = [], {}, []
                for i in sorted(range(len(self.items)), key=lambda i: -(self.items[i].get("added") or 0)):
                    m = self.items[i]
                    if len(new) + len(new_series) >= self.cfg["new_count"] or (m.get("added") or 0) < cutoff:
                        break
                    if i in self.series_of:                # new episodes: their series, once
                        if self.series_of[i] not in new_series:
                            new_series.append(self.series_of[i])
                        continue
                    dk = os.path.dirname(m["path"])
                    if per_dir.get(dk, 0) >= 3:            # a new season doesn't fill the list
                        continue
                    per_dir[dk] = per_dir.get(dk, 0) + 1
                    new.append(i)
                fav = []
                if self.user:
                    fav = [i for i in range(len(self.items)) if self.stars(self.items[i]) >= 4]
                    fav.sort(key=lambda i: (-self.stars(self.items[i]), sort_key(self.items[i]["title"])))
                    new = [i for i in new if i not in set(fav)]
                shown = set(new) | set(fav)
                recent = list(dict.fromkeys(pos[p] for p in self.history
                                            if p in pos and pos[p] not in shown))[:10]
                shown |= set(recent)
                rows += [("movie", i, "fav") for i in fav]
                rows += [("series", k, "new") for k in new_series]
                rows += [("movie", i, "new") for i in new]
                rows += [("movie", i, "recent") for i in recent]
                rows += [r for r in self.main_rows
                         if (r[1] not in shown if r[0] == "movie" else r[1] not in new_series)]
            elif anchored:
                start = " ".join(toks)
                rows = self.search_rows(lambda m: key(m["title"]).startswith(start),
                                        lambda s: key(s["name"]).startswith(start))
            else:
                # short words ("er", "7") must start a word, longer ones can be anywhere
                pats = [(" " + t) if len(t) <= 2 else t for t in toks]
                def hit(m):
                    return all(t in m["_key"] for t in pats)
                rows = self.search_rows(hit, hit)
            n = sum(len(self.series[r[1]]["items"]) if r[0] == "series" else 1
                    for r in rows if r[2] not in ("recent", "new", "fav"))
            self.qlabel.set_text(self.qshow(f"{SHELF_NAMES[self.shelf]}: " if self.shelf
                                            else "Search titles: "))
            self.status.set_text((f"{n} home movies still have number names · → then Rename…"
                                  if self.shelf == "dated" else
                                  (f"No movies yet · rate movies 3–5 stars{' as ' + self.user if self.user else ''} "
                                   "to fill this list") if self.shelf == "fav" and n == 0 else
                                  f"{n} videos · ← → on the list button: other lists" if self.shelf
                                  else f"{n} of {len(self.items)} videos")
                                 + ("  (scanning…)" if self.scanning else ""))
        elif self.sel_actor:
            a = self.actors[self.sel_actor]
            ms = sorted(a["movies"], key=lambda x: (-(self.items[x[0]]["year"] or 0),
                                                     sort_key(self.items[x[0]]["title"])))
            rows = [("movie", i, role_text(c)) for i, c in ms]
            if len(self.unique_movies(self.sel_actor)) > 1:
                rows.insert(0, ("shuffle", self.sel_actor, None))
            other = a.get("other") or []
            if other:
                rows.append(("header", self.sel_actor, None))
                rows += [("film", self.sel_actor, j) for j in range(len(other))]
            self.qlabel.set_text(f"Movies with {a['name']}")
            self.status.set_text(f"{len(a['movies'])} videos"
                                 + (f" · {len(other)} other films" if other else "")
                                 + " · Back: actor list")
        else:
            toks = key(self.query.lstrip("^")).split()
            if toks:
                start = " ".join(toks)
                def hit(k):
                    if anchored:
                        return k.startswith(start)
                    words = k.split()
                    return all(any(w.startswith(t) for w in words) for t in toks)
                ks = [k for k in self.actor_keys if hit(k)]
                ks.sort(key=lambda k: (-len(self.actors[k]["movies"]), k))
                rows = [("actor", k, None) for k in ks[:300]]
                self.status.set_text(f"{len(ks)} actors and directors match")
            else:
                # nothing typed: favourite actors first (most liked movies, then most videos)
                fav = self.fav_actors()
                ks = sorted((k for k in fav if k in self.actors),
                            key=lambda k: (-fav[k], -len(self.actors[k]["movies"]), k))[:60]
                rows = [("actor", k, None) for k in ks]
                who = self.user or "anyone"
                self.status.set_text(
                    (f"{len(ks)} favourite actors (from movies {who} rated 3–5 stars)"
                     if ks else "Rate movies 3–5 stars to see favourite actors here")
                    + f" · type to search all {len(self.actors)}")
            self.qlabel.set_text(self.qshow("Search actors: "))
        self.rows = rows
        self.tree.set_model(None)
        self.store.clear()
        for kind, ref, extra in rows:
            if kind == "movie":
                m = self.items[ref]
                tag = extra if extra in ("recent", "new", "fav") else None
                self.store.append([self.movie_markup(m, None if tag else extra, tag)])
            elif kind == "series":
                s = self.series[ref]
                new = "<span foreground='#f5c518'><b>NEW</b></span>  " if extra == "new" else ""
                self.store.append([f"{new}<span foreground='#f5c518'>▤</span> <b>{self.esc(s['name'])}</b>   <span foreground='#a0a0aa'>"
                                   f"{len(s['items'])} videos</span>"
                                   + self.watched_mark(max(self.last_watched(self.items[i]) for i in s["items"]))])
            elif kind == "shuffle":
                n = len(self.unique_movies(ref))
                self.store.append([f"<span foreground='#f5c518'><b>Shuffle play</b></span>   "
                                   f"<span foreground='#a0a0aa'>all {n} videos in random order</span>"])
            elif kind == "save":
                self.store.append([f"<span foreground='#f5c518'><b>✔ Save</b></span>   "
                                   f"{self.esc(extra)}"])
            elif kind == "cancel":
                self.store.append(["<b>✖ Cancel</b>   <span foreground='#a0a0aa'>keep the old name</span>"])
            elif kind == "delyes":
                t = os.path.splitext(os.path.basename(ref))[0]
                self.store.append([f"<span foreground='#ff6b6b'><b>🗑 Delete</b></span>   {self.esc(t)}"])
            elif kind == "delno":
                self.store.append(["<b>✖ Cancel</b>   <span foreground='#a0a0aa'>keep it</span>"])
            elif kind == "header":
                n = len(self.actors[ref]["other"])
                self.store.append([f"<span foreground='#a0a0aa'><b>Other films</b>   "
                                   f"{n} not in your library</span>"])
            elif kind == "film":
                t, y, ch, fid = self.actors[ref]["other"][extra]
                rt = self.rt.get(fid)
                self.store.append([f"<span foreground='#8a8a94'>{self.esc(t)}"
                                   + (f" ({y})" if y else "") + "</span>"
                                   + (f"   <span foreground='{RT_COLOR}'>{rt_stars(rt)}</span>" if rt is not None else "")
                                   + (f"   <span foreground='#6a6a74'>{self.esc(role_text(ch))}</span>" if ch else "")])
            else:
                a = self.actors[ref]
                n = len(a["movies"])
                self.store.append([f"<b>{self.esc(a['name'])}</b>   <span foreground='#a0a0aa'>"
                                   f"{n} video{'s' if n != 1 else ''}</span>"])
        self.tree.set_model(self.store)
        for b, on in ((self.btn_title, self.mode == "title"), (self.btn_actor, self.mode == "actor")):
            (b.get_style_context().add_class if on else b.get_style_context().remove_class)("mode-on")
        idx = 0
        if old is not None and old in rows:
            idx = rows.index(old)
        if rows:
            self.tree.set_cursor(Gtk.TreePath(idx), None, False)
            self.tree.scroll_to_cell(Gtk.TreePath(idx), None, True, 0.3, 0)
        self.update_details()

    def cursor_index(self):
        path, _ = self.tree.get_cursor()
        return path.get_indices()[0] if path is not None else None

    def current_row(self):
        i = self.cursor_index()
        return self.rows[i] if i is not None and i < len(self.rows) else None

    def update_details(self):
        for b in self.cast_buttons:
            self.cast_box.remove(b)
        self.cast_buttons = []
        if not hasattr(self, "sub_lang"):
            self.sub_lang = {}           # subtitle file -> guessed language
        row = self.current_row()
        if row is None:
            self.show_image(None)
            self.d_title.set_text("No matches" if (self.query or self.sel_actor) else "")
            self.d_info.set_text("")
            return
        kind, ref, _ = row
        self.show_image((self.items[ref].get("image") or self.frame_for(self.items[ref])) if kind == "movie"
                        else self.series[ref]["image"] if kind == "series"
                        else (self.actors.get(ref) or {}).get("photo"))
        if kind == "movie":
            m = self.items[ref]
            self.d_title.set_text(m["title"] + (f" ({m['year']})" if m["year"] else ""))
            rel = os.path.relpath(os.path.dirname(m["path"]), m.get("root") or "/")
            gb = m["size"] / 1024 ** 3
            size = f"{gb:.1f} GB" if gb >= 1 else f"{m['size'] / 1024 ** 2:.0f} MB"
            seen = self.watched.get(m["path"])
            last = ""
            if seen and seen[0]:
                last = f"\nLast watched {when(seen[0])}" + (f" · {seen[1]} times" if seen[1] > 1 else "")
            sp = self.positions.get(m["path"])
            if sp:
                last += f"\nStopped at {hms(sp['pos'])} of {hms(sp['length'])}"
            info = self.media.get(m["path"])
            if info and info[0] != m["size"]:
                info = None                               # file changed since it was looked at
            if info is None:
                self.probe_media(m)
            length = (info[1] if info else None) or (sp["length"] if sp and sp.get("length") else None)
            if length:
                size += f"  ·  {length_text(length)}"
            dirs = m.get("directors") or []
            copies = m.get("copies") or []
            more = ""
            if copies:
                sz = ", ".join(f"{c['size'] / 1024 ** 3:.1f} GB" for c in copies[:4])
                more = f"\n{len(copies) + 1} copies · plays this one · others: {sz}"
            rt = self.rt_of(m)
            self.d_info.set_text((f"Directed by {', '.join(dirs)}\n" if dirs else "")
                                 + (f"Rotten Tomatoes {rt}%  {rt_stars(rt)}\n" if rt is not None else "")
                                 + f"{'' if rel == '.' else rel + chr(10)}{size}{more}{last}"
                                 + ("" if m["cast"] else "\nNo cast list"))
            if self.user:
                n = self.stars(m)
                b = self.button(f"{self.user}'s rating: " + (STAR * n + HOLLOW * (5 - n) if n else "none")
                                + "  ·  OK changes it", lambda _b, mm=m: self.cycle_rating(mm), "cast")
                b.get_child().set_xalign(0)
                self.cast_box.pack_start(b, False, False, 0)
                self.cast_buttons.append(b)
            if is_home_movie(m["path"]):
                b = self.button("Rename…  ·  give this home movie a name",
                                lambda _b, mm=m: self.start_rename(mm), "cast")
                b.get_child().set_xalign(0)
                self.cast_box.pack_start(b, False, False, 0)
                self.cast_buttons.append(b)
                b = self.button(self.yt_label(m["path"]), lambda _b, mm=m: self.yt_upload(mm), "cast")
                b.get_child().set_xalign(0)
                self.cast_box.pack_start(b, False, False, 0)
                self.cast_buttons.append(b)
                self.yt_button = (b, m["path"])
            # last_stop is newer and more exact; the resume point is what's left after a restart
            stop_at = self.__dict__.get("last_stop", {}).get(m["path"]) or (sp or {}).get("pos")
            if not m.get("image") and stop_at:
                b = self.button(f"Picture: use the scene at {hms(stop_at)} (where you stopped)",
                                lambda _b, mm=m, at=stop_at: self.picture_from(mm, at), "cast")
                b.get_child().set_xalign(0)
                self.cast_box.pack_start(b, False, False, 0)
                self.cast_buttons.append(b)
            on, off = subtitle_files(m["path"])
            inner = info[2] if info else []
            if on or off or inner:                # off unless turned on for this movie
                if on:
                    lang = self.sub_lang.setdefault(on[0], subtitle_language(on[0]))
                elif inner:
                    lang = LANG_NAMES.get(inner[0], inner[0] if inner[0] != "?" else "")
                else:
                    lang = self.sub_lang.setdefault(off[0], subtitle_language(off[0]))
                text = (("Subtitles: on" + (f" ({lang})" if lang else "") + "  ·  OK turns them off")
                        if self.subs_on(m) else
                        "Subtitles: off" + (f" ({lang} available)" if lang else "") + "  ·  OK turns them on")
                b = self.button(text, lambda _b, mm=m: self.toggle_subs(mm), "cast")
                b.get_child().set_xalign(0)
                self.cast_box.pack_start(b, False, False, 0)
                self.cast_buttons.append(b)
            people = [(n, "director") for n in dirs] + [tuple(c) for c in m["cast"]]
            for name, char in people[:15]:
                b = self.button(name + (f"  ·  {char}" if char else ""),
                                lambda _b, n=name: self.show_actor(key(n)), "cast")
                b.get_child().set_xalign(0)
                b.get_child().set_ellipsize(Pango.EllipsizeMode.END)
                self.cast_box.pack_start(b, False, False, 0)
                self.cast_buttons.append(b)
            b = self.button("🔒  Delete…  ·  needs the PIN", lambda _b, mm=m: self.start_delete(mm), "cast")
            b.get_child().set_xalign(0)
            b.set_margin_top(14)
            self.cast_box.pack_start(b, False, False, 0)
            self.cast_buttons.append(b)
            self.cast_box.show_all()
        elif kind in ("delyes", "delno"):
            files = delete_plan(ref, self.cfg["extensions"])
            self.d_title.set_text("Delete video")
            self.d_info.set_text("These files go to the .deleted folder:\n\n"
                                 + "\n".join("  " + f for f in files)
                                 + "\n\nType the PIN, then OK on Delete." if kind == "delyes"
                                 else "OK: keep it")
        elif kind in ("save", "cancel"):
            old = os.path.basename(ref)
            self.d_title.set_text("Rename home movie")
            self.d_info.set_text(f"Now: {old}\n\n"
                                 + (f"New: {row[2]}{os.path.splitext(old)[1]}\n\nThe picture, subtitles "
                                    "and watch history move with it." if kind == "save"
                                    else "OK: keep the old name"))
        elif kind in ("header", "film"):
            a = self.actors[ref]
            if kind == "header":
                self.d_title.set_text("Other films")
                self.d_info.set_text(f"Films with or directed by {a['name']} that aren't in "
                                     "your library (from TMDb). They can't be played here.")
            else:
                t, y, ch, fid = a["other"][row[2]]
                rt = self.rt.get(fid)
                self.d_title.set_text(t + (f" ({y})" if y else ""))
                self.d_info.set_text((f"{a['name']}: {role_text(ch)}\n\n" if ch else f"With {a['name']}\n\n")
                                     + (f"Rotten Tomatoes {rt}%  {rt_stars(rt)}\n" if rt is not None else "")
                                     + "Not in your library")
        elif kind == "series":
            s = self.series[ref]
            eps = [self.items[i] for i in s["items"]]
            seen = sum(1 for m in eps if self.watched.get(m["path"], (None,))[0])
            self.d_title.set_text(s["name"])
            self.d_info.set_text(f"{len(eps)} videos" + (f" · {seen} played" if seen else "") + "\n\n"
                                 + "\n".join(m["title"] for m in eps[:8])
                                 + ("\n…" if len(eps) > 8 else "") + "\n\nOK: show them")
        elif kind == "shuffle":
            a = self.actors[ref]
            n = len(self.unique_movies(ref))
            self.d_title.set_text(f"Shuffle play: {a['name']}")
            self.d_info.set_text(f"Plays all {n} videos with {a['name']} in random order, "
                                 "one after another, each from the beginning.\n\n"
                                 "When one finishes, the next starts by itself.\n"
                                 "Back during a movie stops the shuffle and returns here.\n\n"
                                 "OK: start")
        else:
            a = self.actors[ref]
            self.d_title.set_text(a["name"])
            titles = [self.items[i]["title"] for i, _ in a["movies"][:8]]
            self.d_info.set_text(f"{len(a['movies'])} videos\n\n" + "\n".join(titles)
                                 + ("\n…" if len(a["movies"]) > 8 else "") + "\n\nOK: show them")

    # ---------------------------------------------------------- people and ratings
    def user_label(self):
        return f"Who: {self.user or 'Everyone'}"

    def next_user(self):
        people = [None] + self.cfg["people"]
        i = people.index(self.user) if self.user in people else 0
        self.user = people[(i + 1) % len(people)]
        self.db.set_setting("user", self.user or "")
        self.ratings = self.db.ratings(self.user) if self.user else {}
        self.btn_user.set_label(self.user_label())
        log("who:", self.user or "Everyone")
        self.refresh()
        self.btn_user.grab_focus()

    def stars(self, m):
        """The picked person's stars for a movie (any of its copies), 0 if none."""
        for p in [m["path"]] + [c["path"] for c in m.get("copies") or []]:
            if p in self.ratings:
                return self.ratings[p]
        return 0

    def rate(self, m, n):
        for p in [m["path"]] + [c["path"] for c in m.get("copies") or []]:
            if p != m["path"] and p in self.ratings:      # one rating per movie, on the listed copy
                self.db.set_rating(self.user, p, None)
                del self.ratings[p]
        self.db.set_rating(self.user, m["path"], n)
        if n:
            self.ratings[m["path"]] = n
        else:
            self.ratings.pop(m["path"], None)
        log("rating:", self.user, n or "none", m["path"])

    def cycle_rating(self, m):
        """OK on the rating button: none -> 1 -> ... -> 5 -> none. The list's order
        catches up the next time it's redrawn, so the cursor stays put meanwhile."""
        n = self.stars(m)
        self.rate(m, 0 if n >= 5 else n + 1)
        i = self.cursor_index()
        if i is not None and i < len(self.rows) and self.rows[i][0] == "movie":
            kind, ref, extra = self.rows[i]
            tag = extra if extra in ("recent", "new", "fav") else None
            self.store[i][0] = self.movie_markup(self.items[ref], None if tag else extra, tag)
        self.update_details()
        if self.cast_buttons:
            self.cast_buttons[0].grab_focus()

    def ask_rating(self, idx):
        m = self.items[idx]
        self.rate_idx = idx
        t = m["title"] + (f" ({m['year']})" if m["year"] else "")
        self.rate_label.set_text(f"{self.user}, how many stars for\n{t}?")
        self.rate_box.show()
        n = self.stars(m)
        self.rate_buttons[(n or 3) - 1].grab_focus()

    def answer_rating(self, n):
        idx, self.rate_idx = self.rate_idx, None
        self.rate_box.hide()
        self.tree.grab_focus()
        if idx is not None and n:
            self.rate(self.items[idx], n)
            self.refresh(keep_cursor=True)

    # ---------------------------------------------------------- renaming home movies
    # ---------------------------------------------------------- YouTube uploads
    def yt_entry(self, path):
        try:
            st = os.stat(path)
            with open(YT_STATE) as fh:
                return json.load(fh).get("%d-%d" % (st.st_size, int(st.st_mtime))) or {}
        except (OSError, ValueError):
            return {}

    def yt_label(self, path):
        if not os.path.exists(YT_TOKEN):
            return "YouTube: not set up yet"
        e = self.yt_entry(path)
        st = e.get("state")
        if st == "done":
            return "On YouTube (private) ✓  ·  uploaded " + e.get("uploaded", "")
        if st == "uploading":
            return "YouTube: uploading %d%%…" % e.get("progress", 0)
        if st == "queued":
            return "YouTube: " + (e.get("note") or "waiting to upload…")
        if st == "failed":
            return "YouTube upload failed  ·  OK to try again"
        return "Upload to YouTube  ·  as a private video"

    def yt_upload(self, m):
        path = m["path"]
        if not os.path.exists(YT_TOKEN):
            self.status.set_text("YouTube isn't set up yet: it needs a one-time Google sign-in")
            return
        e = self.yt_entry(path)
        if e.get("state") == "done":
            self.status.set_text("Already on YouTube (private): youtu.be/" + e.get("id", ""))
            return
        if e.get("state") in ("queued", "uploading"):
            return
        subprocess.Popen(["/usr/bin/python3", "-I", YT_UPLOAD, "--queue", path],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        self.status.set_text(f"Uploading {m['title']} to YouTube (private) in the background")
        if self.yt_button and self.yt_button[1] == path:
            self.yt_button[0].set_label("YouTube: waiting to upload…")

    def yt_tick(self):
        if self.visible and self.yt_button and self.yt_button[0] in self.cast_buttons:
            b, path = self.yt_button
            new = self.yt_label(path)
            if b.get_label() != new:
                b.set_label(new)
                b.get_child().set_xalign(0)
        return True

    # ---------------------------------------------------------------- delete
    def start_delete(self, m):
        if self.player is not None:
            self.status.set_text("Stop the video first")
            return
        if not delete_pin():
            self.status.set_text("No PIN set yet: add  pin = 1234  under [delete] in "
                                 "~/.config/popcorn-pi/config.ini")
            return
        self.deleting = m["path"]
        self.rename_saved = (self.mode, self.query, self.sel_actor)
        self.mode, self.query, self.sel_actor = "title", "", None
        self.refresh()
        self.focus_kb()

    def end_delete(self, gone=False):
        mode, query, sel = getattr(self, "rename_saved", ("title", "", None))
        self.deleting = None
        self.mode, self.query, self.sel_actor = mode, query, sel
        self.refresh()
        self.tree.grab_focus()

    def check_pin_and_delete(self, path):
        now = time.time()
        if now < self.pin_locked_until:
            self.status.set_text(f"Too many wrong PINs: try again in {int(self.pin_locked_until - now) // 60 + 1} min")
            return
        pin = delete_pin()
        if len(self.query) != 4:
            self.status.set_text("Type all 4 digits of the PIN first")
            return
        if not pin or not hmac.compare_digest(self.query, pin):
            self.pin_fails += 1
            self.set_q("", 0)
            if self.pin_fails >= 3:
                self.pin_fails, self.pin_locked_until = 0, now + 300
                log("delete: 3 wrong PINs, locked for 5 minutes")
                self.end_delete()
                self.status.set_text("Wrong PIN 3 times: Delete is locked for 5 minutes")
            else:
                self.refresh(keep_cursor=True)
                self.status.set_text(f"Wrong PIN ({3 - self.pin_fails} tries left)")
            return
        self.pin_fails = 0
        self.do_delete(path)

    def do_delete(self, path):
        """Move the video and the files named after it to <library folder>/.deleted/DATE/.
        Nothing is erased: the files can be moved back by hand."""
        m = next((x for x in self.items if x["path"] == path), None)
        if self.player is not None or m is None or not os.path.isfile(path):
            self.status.set_text("Can't delete that now")
            self.end_delete()
            return
        d = os.path.dirname(path)
        dest = os.path.join(m.get("root") or d, ".deleted", time.strftime("%Y-%m-%d"))
        moved = []
        try:
            os.makedirs(dest, exist_ok=True)
            for f in delete_plan(path, self.cfg["extensions"]):
                target, n = os.path.join(dest, f), 1
                while os.path.lexists(target):
                    n += 1
                    target = os.path.join(dest, f"{n}-{f}")
                os.rename(os.path.join(d, f), target)
                moved.append((os.path.join(d, f), target))
        except OSError as e:
            for a, b in reversed(moved):
                try:
                    os.rename(b, a)
                except OSError:
                    pass
            log("delete failed:", path, e)
            self.status.set_text(f"Delete failed: {e.strerror or e}")
            self.end_delete()
            return
        with open(os.path.expanduser("~/popcorn-deleted.txt"), "a") as fh:
            for a, b in moved:
                fh.write(f"{time.strftime('%F %T')}\t{a}\t{b}\n")
        log("deleted (moved to .deleted):", path, f"({len(moved)} files)")
        had_copies = bool(m.get("copies"))
        self.items = [x for x in self.items if x["path"] != path]
        self.index_actors()                   # the lists refer to videos by number
        self.end_delete()
        self.status.set_text(f"Deleted {m['title']}")
        if had_copies:
            self.rescan()                     # another copy of it takes its place
        else:
            snapshot = [{k: v for k, v in x.items() if not k.startswith("_")} for x in self.items]
            threading.Thread(target=save_json, args=(LIBRARY_CACHE, snapshot), daemon=True).start()
            self.refresh()

    def start_rename(self, m):
        self.renaming = m["path"]
        self.rename_saved = (self.mode, self.query, self.sel_actor)
        self.mode, self.query, self.sel_actor = "title", "", None
        stem = os.path.splitext(os.path.basename(m["path"]))[0]
        name = " ".join(HOME_DATE.sub(" ", stem).split())     # the date is added back on Save
        self.set_q(name, len(name))
        self.refresh()
        self.focus_kb()

    def end_rename(self, new_path=None):
        mode, query, sel = getattr(self, "rename_saved", ("title", "", None))
        self.renaming = None
        self.mode, self.query, self.sel_actor = mode, query, sel
        self.refresh()
        if new_path:                     # put the cursor on the renamed movie
            for j, r in enumerate(self.rows):
                if r[0] == "movie" and self.items[r[1]]["path"] == new_path:
                    self.tree.set_cursor(Gtk.TreePath(j), None, False)
                    self.tree.scroll_to_cell(Gtk.TreePath(j), None, True, 0.3, 0)
                    break
        self.tree.grab_focus()

    def finish_rename(self, old, new_stem):
        """Rename a home movie and the files that share its name (picture, subtitles...),
        and move its history and ratings to the new name. Nothing is overwritten."""
        if self.player is not None or not os.path.isfile(old):
            self.status.set_text("Can't rename that file now.")
            return
        d, base = os.path.split(old)
        stem, ext = os.path.splitext(base)
        try:
            names = os.listdir(d)
        except OSError as e:
            self.status.set_text(f"Can't read the folder: {e.strerror}")
            return
        vids = {f for f in names if os.path.splitext(f)[0] == stem
                and os.path.splitext(f)[1].lower() in self.cfg["extensions"]}
        shared = len(vids) > 1                # e.g. 'chloe cheer.mov' and '.mp4': keep sidecars put
        others = [] if shared else [f for f in sorted(names)
                                    if f != base and f.startswith(stem + ".") and f not in vids]
        m_date = HOME_DATE.search(new_stem)
        name, date = (new_stem[:m_date.start()].strip(), m_date.group(0)) if m_date else (new_stem, "")

        def plan(n):                          # n > 1: 'Chloe Cheer 2 (2015-12-17)'
            st = f"{name} {n} {date}".strip() if n > 1 else new_stem
            return [(base, st + ext)] + [(f, st + f[len(stem):]) for f in others]

        n = 1
        moves = plan(n)
        while any(os.path.lexists(os.path.join(d, b)) for _, b in moves) and n < 100:
            n += 1
            moves = plan(n)
        if n >= 100:
            self.status.set_text("That name is already taken.")
            return
        done = []
        try:
            for a, b in moves:
                os.rename(os.path.join(d, a), os.path.join(d, b))
                done.append((a, b))
        except OSError as e:
            for a, b in reversed(done):       # put back what was already renamed
                try:
                    os.rename(os.path.join(d, b), os.path.join(d, a))
                except OSError:
                    pass
            self.status.set_text(f"Rename failed: {e.strerror or e}")
            log("rename failed:", old, e)
            return
        new = os.path.join(d, moves[0][1])
        for (t,) in self.db.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            cols = [c[1] for c in self.db.db.execute(f"PRAGMA table_info({t})")]
            if "path" in cols:
                self.db.db.execute(f"UPDATE OR IGNORE {t} SET path=? WHERE path=?", (new, old))
        self.positions, self.history, self.watched = self.db.positions(), self.db.history(), self.db.info()
        if self.user:
            self.ratings = self.db.ratings(self.user)
        for m in self.items:
            if m["path"] == old:
                m["path"], m["title"], m["year"] = new, os.path.splitext(moves[0][1])[0], None
                if m.get("image", "") and os.path.dirname(m["image"]) == d:
                    nb = dict(moves).get(os.path.basename(m["image"]))
                    if nb:
                        m["image"] = os.path.join(d, nb)
        self.move_picture(old, new)
        log("renamed home movie:", old, "->", new, f"({len(done)} files)")
        self.status.set_text(f"Renamed to {os.path.splitext(moves[0][1])[0]}")
        for m in self.items:                  # update just this entry: a full rescan stalls the menu
            if m["path"] == new:
                m["_key"] = " " + key(m["title"] + " " + str(m["year"] or "") + " "
                                      + (m.get("folder") or "")) + " "
        snapshot = [{k: v for k, v in m.items() if not k.startswith("_")} for m in self.items]
        threading.Thread(target=save_json, args=(LIBRARY_CACHE, snapshot), daemon=True).start()
        self.end_rename(new)

    def move_picture(self, old, new):
        """After a rename: keep the picture taken from the video (it's filed under the
        video's path), where it was last stopped, and its length and subtitle tracks."""
        for m in self.items:
            if m["path"] == new:
                src, dst = frame_path(old, m["size"]), frame_path(new, m["size"])
                try:
                    os.replace(src, dst)
                except FileNotFoundError:
                    pass                          # it has a poster, or no picture was made yet
                except OSError as e:
                    log("rename: can't keep the picture:", new, e)
                self.img_cache.pop(src, None)
                self.img_cache.pop(dst, None)
        for known in (self.media, self.__dict__.get("last_stop", {})):
            if old in known:
                known[new] = known.pop(old)

    def restart(self):
        """Close the menu and start it again (picks up a new version, clears a stuck menu).
        The new copy starts on screen; the lock and control socket are freed by exec."""
        if self.player is not None:
            return
        log("restart requested from the menu")
        self.status.set_text("Restarting…")
        args = [a for a in sys.argv[1:] if a != "--hidden"]

        def go():
            try:
                os.unlink(SOCK)
            except OSError:
                pass
            os.execv(sys.executable, [sys.executable, "-I", os.path.abspath(sys.argv[0])] + args)

        GLib.timeout_add(300, go)       # let "Restarting…" show first

    def toggle_subtitles(self, m):
        """Switch a movie's subtitle files off (rename to <name>.off) or back on. VLC only
        loads a subtitle file whose name matches the video, so this lasts for every
        later playback; a movie playing now keeps what it loaded."""
        on, off = subtitle_files(m["path"])
        done = 0
        for src in on or off:
            dst = src + ".off" if on else src[:-4]
            if os.path.exists(dst):
                continue
            try:
                os.rename(src, dst)
                done += 1
            except OSError as e:
                log("subtitles: can't rename", src, e)
        log("subtitles", "off" if on else "on", f"({done} file{'s' if done != 1 else ''}):", m["path"])
        self.status.set_text(f"Subtitles {'off' if on else 'on'} for {m['title']}"
                             if done else "Couldn't change the subtitle files")
        self.update_details()
        if self.cast_buttons:
            self.cast_buttons[0].grab_focus()

    def frame_for(self, m):
        """The cached frame picture for a video with no poster. If there isn't one yet it's
        made in the background (about a second), one at a time, always for the video
        highlighted most recently, and shown if that video is still selected."""
        out = frame_path(m["path"], m["size"])
        if os.path.exists(out):
            return out
        failed = self.__dict__.setdefault("frames_failed", set())
        if out in failed:
            return None
        self.frame_want = (m["path"], out)
        if getattr(self, "frame_worker", False):
            return None
        self.frame_worker = True

        def work():
            while True:
                want = self.frame_want
                if want is None:
                    break
                self.frame_want = None
                path, dst = want
                ok = os.path.exists(dst) or grab_frame(path, dst)
                GLib.idle_add(self.frame_done, path, dst, ok)
            self.frame_worker = False
        threading.Thread(target=work, daemon=True).start()
        return None

    def picture_from(self, m, at):
        """Replace a video's made-up picture with the scene where it was stopped."""
        out, path = frame_path(m["path"], m["size"]), m["path"]
        self.status.set_text(f"Taking the picture at {hms(at)}…")

        def work():
            ok = grab_frame(path, out, at)

            def done():
                if ok:
                    self.keep_resume(path, at)
                self.img_cache.pop(out, None)          # show the new picture, not the old one
                self.__dict__.setdefault("frames_failed", set()).discard(out)
                self.status.set_text(f"New picture for {m['title']}" if ok else "Couldn't take the picture")
                row = self.current_row()
                if ok and row and row[0] == "movie" and self.items[row[1]]["path"] == path:
                    self.img_want = None
                    self.show_image(out)
                log("picture from", hms(at), "for", path, "ok" if ok else "failed")
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    def keep_resume(self, path, at):
        """After taking a picture at `at`: if the movie was only played to find that scene
        (stopped before the old resume point), put the old resume point back."""
        rb = self.__dict__.get("resume_before", {}).pop(path, None)
        if not rb or at >= rb["pos"]:
            return
        self.positions[path] = rb
        self.db.set_position(path, rb["pos"], rb.get("length"))
        log("picture: kept the resume point", path, hms(rb["pos"]))
        row = self.current_row()
        if row and row[0] == "movie" and self.items[row[1]]["path"] == path:
            self.update_details()

    def frame_done(self, path, out, ok):
        if not ok:
            self.frames_failed.add(out)
            return False
        row = self.current_row()
        if row and row[0] == "movie" and self.items[row[1]]["path"] == path \
                and not self.items[row[1]].get("image"):
            self.show_image(out)
        return False

    def probe_media(self, m):
        """Read a video's length and inner subtitle tracks in the background (ffprobe takes
        ~0.3 s), remember them, and redraw the details if that movie is still selected."""
        path, size = m["path"], m["size"]
        if path in self.media_busy:
            return
        self.media_busy.add(path)

        def work():
            length, tracks = media_info(path)

            def done():
                self.media_busy.discard(path)
                self.media[path] = [size, length, tracks]
                if len(self.media_busy) == 0:
                    snap = dict(self.media)
                    threading.Thread(target=save_json, args=(MEDIA_CACHE, snap), daemon=True).start()
                row = self.current_row()
                if row and row[0] == "movie" and self.items[row[1]]["path"] == path:
                    self.update_details()
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    def subs_on(self, m):
        return self.db.setting("subs:" + m["path"]) == "1"

    def toggle_subs(self, m):
        """Subtitles are off for every movie (VLC starts with --no-spu) unless turned on
        here for this one. Turning them on also renames switched-off .srt.off files back."""
        k = "subs:" + m["path"]
        if self.subs_on(m):
            self.db.set_setting(k, None)
            state = "off"
        else:
            self.db.set_setting(k, "1")
            on, off = subtitle_files(m["path"])
            if off and not on:
                for src in off:
                    if not os.path.exists(src[:-4]):
                        try:
                            os.rename(src, src[:-4])
                        except OSError as e:
                            log("subtitles: can't rename", src, e)
            state = "on"
        log("subtitles", state, m["path"])
        self.status.set_text(f"Subtitles {state} for {m['title']}")
        self.update_details()
        if self.cast_buttons:
            self.cast_buttons[0].grab_focus()

    def toggle_inner_subs(self, m):
        """Subtitles stored inside the video can't be renamed away: remember the choice and
        start VLC without subtitles (--no-spu) for this video."""
        k = "nosubs:" + m["path"]
        hidden = self.db.setting(k) == "1"
        self.db.set_setting(k, None if hidden else "1")
        log("inner subtitles", "on" if hidden else "off", m["path"])
        self.status.set_text(f"Subtitles {'on' if hidden else 'off'} for {m['title']}")
        self.update_details()
        if self.cast_buttons:
            self.cast_buttons[0].grab_focus()

    def show_image(self, path):
        """Show the movie's picture; it's read in the background so moving through the
        list stays quick, and only the latest selection's picture is shown."""
        self.img_want = path
        if not path:
            self.d_image.clear()
            self.d_image.hide()
            return
        if path in self.img_cache:
            pb = self.img_cache[path]
            if pb:
                self.d_image.set_from_pixbuf(pb)
                self.d_image.show()
            else:
                self.d_image.hide()
            return
        self.d_image.hide()
        w, h = self.img_w, self.img_h

        def work():
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, w, h, True)
                pb = pb.apply_embedded_orientation() or pb
            except Exception:
                pb = None
            GLib.idle_add(done, pb)

        def done(pb):
            if len(self.img_cache) > 200:
                self.img_cache.clear()
            self.img_cache[path] = pb
            if self.img_want == path:
                self.show_image(path)
            return False

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------- actions
    def set_mode(self, mode):
        self.renaming = None
        self.deleting = None
        self.nav_stack, self.sel_series = [], None
        if self.shelf:
            self.set_shelf(None)
        self.mode, self.sel_actor, self.query = mode, None, ""
        self.refresh()

    def type_char(self, ch):
        if self.sel_actor:
            self.sel_actor, self.query = None, self.saved_query
            self.nav_stack = []
        if self.sel_series and not self.renaming and not self.deleting:      # typing: a new search
            self.sel_series, self.query, self.nav_stack = None, "", []
        pos = self.qcur()
        if ch == " " and (pos == 0 or self.query[pos - 1] == " "):
            return
        if ch == "^" and self.renaming:
            return
        if self.deleting:                   # the PIN: digits only, 4 at most
            if ch.isdigit() and len(self.query) < 4:
                self.set_q(self.query + ch, len(self.query) + 1)
                self.refresh(keep_cursor=True)
            return
        if ch == "^":                   # "starts with": always goes at the front
            if not self.query.startswith("^"):
                self.set_q("^" + self.query, pos + 1)
                self.refresh()
            return
        if ch.isalpha():
            ch = ch.upper() if (self.shift or ch.isupper()) else ch.lower()
            if self.shift == 1:         # Shift once: just this letter
                self.set_shift(0)
        self.set_q(self.query[:pos] + ch + self.query[pos:], pos + 1)
        self.refresh()

    def delete_char(self):
        if self.sel_series and not self.renaming and not self.deleting:
            self.back("list")
            return
        pos = self.qcur()
        if pos > 0:
            self.set_q(self.query[:pos - 1] + self.query[pos:], pos - 1)
            self.refresh()

    # the search text's cursor: only valid while the text is what was being edited
    def qcur(self):
        if self.qpos is not None and self._qref == self.query and self.qpos <= len(self.query):
            return self.qpos
        return len(self.query)

    def set_q(self, q, pos):
        self.query, self.qpos, self._qref = q, pos, q

    def qshow(self, prefix):
        pos = self.qcur()
        return f"{prefix}{self.query[:pos]}▏{self.query[pos:]}"

    def move_cursor(self, step):
        pos = max(0, min(len(self.query), self.qcur() + step))
        self.set_q(self.query, pos)
        self.refresh(keep_cursor=True)

    def press_shift(self):
        self.set_shift((self.shift + 1) % 3)

    def set_shift(self, n):
        self.shift = n
        self.btn_shift.set_label(SHIFT_LABELS[n])
        ctx = self.btn_shift.get_style_context()
        (ctx.add_class if n else ctx.remove_class)("mode-on")

    def shelf_label(self):
        return f"◀   {SHELF_NAMES[self.shelf]}   ▶"

    def set_shelf(self, shelf):
        self.shelf, self.sel_series = shelf, None
        if shelf:
            self.mode, self.sel_actor = "title", None
        self.btn_dated.set_label(self.shelf_label())
        ctx = self.btn_dated.get_style_context()
        (ctx.add_class if shelf else ctx.remove_class)("mode-on")
        self.refresh()

    def step_shelf(self, step):
        i = SHELVES.index(self.shelf)
        self.set_shelf(SHELVES[(i + step) % len(SHELVES)])

    def shelf_ok(self):
        """OK on the list button: the first press shows home movies; afterwards it moves
        into the list."""
        if self.shelf is None:
            self.set_shelf("dated")
        elif self.rows:
            self.last_kb = self.btn_dated
            self.tree.set_cursor(Gtk.TreePath(0), None, False)
            self.tree.grab_focus()

    def shelf_items(self):
        """Indexes of the videos on the picked list, in the order to show them."""
        items, sh = self.items, self.shelf

        def name(m):
            return os.path.splitext(os.path.basename(m["path"]))[0]
        if sh == "dated":
            out = [i for i, m in enumerate(items)
                   if is_home_movie(m["path"]) and NUMBER_NAME.fullmatch(name(m))]
            return sorted(out, key=lambda i: name(items[i]))
        if sh == "recent":
            # everything watched, newest first (a second copy counts for its movie)
            idx = {}
            for i, m in enumerate(items):
                idx.setdefault(m["path"], i)
                for c in m.get("copies") or []:
                    idx.setdefault(c["path"], i)
            best = {}
            for p, (t, _n) in self.watched.items():
                i = idx.get(p)
                if i is not None and t and t > best.get(i, 0):
                    best[i] = t
            return sorted(best, key=lambda i: -best[i])
        if sh == "auto":
            out = [i for i, m in enumerate(items) if not m.get("image")]
            return sorted(out, key=lambda i: sort_key(items[i]["title"]))
        if sh in ("christmas", "halloween"):
            folder = "christmas" if sh == "christmas" else "halloween movies"
            rx = CHRISTMAS if sh == "christmas" else HALLOWEEN
            out = [i for i, m in enumerate(items)
                   if any(part.strip().lower() == folder for part in m["path"].split(os.sep))
                   or rx.search(m["title"] + " " + (m.get("folder") or ""))]
            return sorted(out, key=lambda i: sort_key(items[i]["title"]))
        if sh == "fav":
            # favourite actors: the main cast of movies rated 3-5 stars (by the person
            # picked under Who, or by anyone); then their movies Rotten Tomatoes rates highly
            favs = set(self.fav_actors())
            out = []
            for i, m in enumerate(items):
                rt = self.rt_of(m)
                if rt is None or rt < FAV_RT:
                    continue
                if favs & {key(n) for n, _c in (m.get("cast") or [])[:FAV_CAST]}:
                    out.append((-rt, sort_key(m["title"]), i))
            return [i for *_x, i in sorted(out)]
        return list(range(len(items)))

    def fav_actors(self):
        """{actor key: how many of the liked movies they're in}: the main cast of movies
        rated 3-5 stars by the person picked under Who (or by anyone, for Everyone)."""
        if self.user:
            liked = {p for p, n in self.ratings.items() if n >= 3}
        else:
            liked = {p for (p,) in self.db.db.execute("SELECT path FROM ratings WHERE stars >= 3")}
        count = {}
        for m in self.items:
            if m["path"] in liked or any(c["path"] in liked for c in m.get("copies") or []):
                for k in {key(n) for n, _c in (m.get("cast") or [])[:FAV_CAST]}:
                    if k:
                        count[k] = count.get(k, 0) + 1
        return count

    def clear_query(self):
        self.query, self.sel_actor, self.sel_series = "", None, None
        self.nav_stack = []
        self.refresh()

    def snapshot(self):
        """What's on screen now: list, search, actor and highlighted row."""
        row = self.current_row()
        at = None
        if row and row[0] == "movie":
            at = ("movie", self.items[row[1]]["path"])
        elif row and row[0] in ("actor", "series"):
            at = (row[0], row[1])
        return (self.mode, self.query, self.sel_actor, self.sel_series, self.shelf, at)

    def restore(self, snap):
        mode, query, sel, series, shelf, at = snap
        self.sel_series = series if series in self.series else None
        if shelf != self.shelf:
            self.shelf = shelf
            self.btn_dated.set_label(self.shelf_label())
            ctx = self.btn_dated.get_style_context()
            (ctx.add_class if shelf else ctx.remove_class)("mode-on")
        self.mode, self.query, self.sel_actor = mode, query, sel
        self.refresh()
        if at:
            for j, r in enumerate(self.rows):
                if (at[0] == "movie" and r[0] == "movie" and self.items[r[1]]["path"] == at[1]) or \
                   (at[0] in ("actor", "series") and r[0] == at[0] and r[1] == at[1]):
                    self.tree.set_cursor(Gtk.TreePath(j), None, False)
                    self.tree.scroll_to_cell(Gtk.TreePath(j), None, True, 0.3, 0)
                    break
        self.tree.grab_focus()

    def show_actor(self, k):
        if k not in self.actors:
            return
        if not self.sel_actor:
            self.saved_query = self.query if self.mode == "actor" else ""
        # Back returns here: the title search, the actor search, or the actor whose
        # movie this actor was picked from, with the same row highlighted
        self.nav_stack = (self.nav_stack + [self.snapshot()])[-20:]
        self.mode, self.sel_actor, self.sel_series = "actor", k, None
        self.refresh()
        self.tree.grab_focus()

    def activate_row(self):
        row = self.current_row()
        if row is None:
            return
        kind, ref, _ = row
        if kind in ("header", "film"):
            return                          # not in the library: nothing to play
        if kind == "delyes":
            self.check_pin_and_delete(ref)
            return
        if kind == "delno":
            self.end_delete()
            return
        if kind == "save":
            self.finish_rename(ref, row[2])
            return
        if kind == "cancel":
            self.end_rename()
            return
        if kind == "actor":
            self.show_actor(ref)
        elif kind == "series":
            self.open_series(ref)
        elif kind == "shuffle":
            self.start_shuffle(ref)
        else:
            self.queue = []
            self.play(ref)

    def unique_movies(self, actor_key):
        """The actor's videos, with second copies of the same movie left out."""
        seen, out = set(), []
        for i, _ in self.actors[actor_key]["movies"]:
            m = self.items[i]
            k = (sort_key(m["title"]), m["year"])
            if k not in seen:
                seen.add(k)
                out.append(i)
        return out

    def start_shuffle(self, actor_key):
        order = self.unique_movies(actor_key)
        random.shuffle(order)
        self.queue, self.queue_name = order, self.actors[actor_key]["name"]
        log(f"shuffle: {len(order)} videos with {self.queue_name}")
        self.play_next()

    def play_next(self):
        while self.queue:
            idx = self.queue.pop(0)
            if os.path.exists(self.items[idx]["path"]):
                self.play(idx, start=0)
                if self.player is not None:
                    return True
        self.queue_name = None
        return False

    def play(self, idx, start=None):
        m = self.items[idx]
        if not os.path.exists(m["path"]):
            self.status.set_text("That file isn't there any more. Try Rescan.")
            return
        sp = self.positions.get(m["path"])
        if start is None and sp:
            if self.cfg["resume"] == "ask":
                self.ask_resume(idx, sp)
                return
            start = sp["pos"] if self.cfg["resume"] == "always" else 0
        # the resume point before this viewing: "Picture: use the scene" puts it back if
        # the viewing was only to find a scene earlier in the movie
        self.__dict__.setdefault("resume_before", {})[m["path"]] = dict(sp) if sp else None
        cmd = list(self.cfg["command"])
        if os.path.basename(cmd[0]).startswith(("vlc", "cvlc")) and not self.subs_on(m):
            cmd.append("--no-spu")                  # subtitles off unless turned on for this movie
        if start and os.path.basename(cmd[0]).startswith(("vlc", "cvlc")):
            cmd.append(f"--start-time={max(0, int(start) - 5)}")    # back up 5 s for context
        try:
            self.player = subprocess.Popen(cmd + [m["path"]],
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            self.status.set_text(f"Couldn't start the player: {e}")
            return
        self.watch_id = self.db.start_watch(m["path"], start)
        self.history = self.db.history()
        self.watched = self.db.info()
        log("playing", m["path"], f"from {hms(start)}" if start else "")
        self.playing_path, self.player_bus, self.cur_pos = m["path"], None, None
        # Leave the menu's window open behind VLC (just stop treating it as on screen), so
        # when VLC closes the menu is already there instead of a flash of the desktop.
        self.visible = False
        self.play_gen = getattr(self, "play_gen", 0) + 1
        self.pos_t = 0.0
        GLib.timeout_add(250, self.watch_player, self.play_gen)

    def watch_player(self, gen=None):
        """Every 250 ms: notice VLC closing, and read its position so that Back saves the
        moment it was pressed. (Every 2 s while VLC isn't answering.)"""
        if gen is not None and gen != getattr(self, "play_gen", 0):
            return False                    # an older movie's timer
        if self.player is not None and self.player.poll() is None:
            now = time.monotonic()
            if now >= self.pos_t:
                self.pos_t = now + (0 if self.track_position() else 2 if self.cur_pos else 0.5)
            if now - self.pos_saved_t > 10:
                self.save_position()
            return True
        if self.player is None:
            return False
        done = bool(self.cur_pos) and finished(*self.cur_pos)
        ended_path = self.playing_path
        self.save_position(final=True)
        self.player = self.player_bus = self.playing_path = self.cur_pos = None
        if self.queue:
            if done and self.play_next():          # watched to the end: next one in the shuffle
                return False
            log(f"shuffle stopped ({len(self.queue)} not played)")
            self.queue, self.queue_name = [], None
        self.show_menu()
        self.refresh(keep_cursor=True)
        self.tree.grab_focus()
        # no rating pop-up after a movie: rate it from the details panel instead
        return False

    # resume support: VLC's position over MPRIS (session D-Bus)
    def dbus_call(self, name, path, iface, method, params=None, rtype=None):
        if self._bus is None:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return self._bus.call_sync(name, path, iface, method, params,
                                   GLib.VariantType(rtype) if rtype else None,
                                   Gio.DBusCallFlags.NONE, 1000, None).unpack()

    def find_player_bus(self):
        """The MPRIS name of the VLC this menu started (matched by process id)."""
        try:
            names = self.dbus_call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                   "org.freedesktop.DBus", "ListNames", None, "(as)")[0]
            for n in names:
                if n.startswith("org.mpris.MediaPlayer2.vlc"):
                    pid = self.dbus_call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                         "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                                         GLib.Variant("(s)", (n,)), "(u)")[0]
                    if pid == self.player.pid:
                        return n
        except GLib.Error:
            pass
        return None

    def player_prop(self, name):
        return self.dbus_call(self.player_bus, "/org/mpris/MediaPlayer2",
                              "org.freedesktop.DBus.Properties", "Get",
                              GLib.Variant("(ss)", ("org.mpris.MediaPlayer2.Player", name)),
                              "(v)")[0]

    def track_position(self):
        """Read VLC's position into cur_pos; True if it gave one."""
        if self.player is None:
            return False
        if self.player_bus is None:
            self.player_bus = self.find_player_bus()
            if self.player_bus is None:
                return False
        try:
            pos = self.player_prop("Position") / 1e6
            if pos <= 0:            # VLC says 0 while it's opening or closing: not a real place
                return False
            length = self.cur_pos[1] if self.cur_pos else \
                (self.player_prop("Metadata").get("mpris:length") or 0) / 1e6
        except (GLib.Error, AttributeError, TypeError):
            return False
        if length > 0:
            self.cur_pos = (pos, length)
        return length > 0

    def save_position(self, final=False):
        self.pos_saved_t = time.monotonic()
        if not self.playing_path or not self.cur_pos:
            if final and self.watch_id:       # closed before it got going: keep the resume point
                self.db.end_watch(self.watch_id, None, None, False)
                self.watch_id = None
            return
        pos, length = self.cur_pos
        if final and pos >= 1:
            # where it was last stopped, even in the first minute: for "Picture: use the scene"
            self.__dict__.setdefault("last_stop", {})[self.playing_path] = pos
        before = self.positions.get(self.playing_path)
        if finished(pos, length):
            self.positions.pop(self.playing_path, None)      # watched
        elif pos < resume_from(length):
            pass        # stopped right at the start: keep any earlier resume point
        else:
            self.positions[self.playing_path] = {"pos": round(pos), "length": round(length),
                                                 "t": int(time.time())}
        after = self.positions.get(self.playing_path)
        if after != before:
            self.db.set_position(self.playing_path, after and after["pos"],
                                    (after or {}).get("length", length))
        if final and self.watch_id:
            self.db.end_watch(self.watch_id, pos, length, finished(pos, length))
            self.watch_id = None
        if after != before:
            if final:
                log("position", self.playing_path, hms(pos), "of", hms(length),
                    "(saved)" if self.playing_path in self.positions else "(cleared)")

    def pause_for_tv_off(self):
        """TV turned off: pause any VLC and save where the menu's movie was."""
        try:
            names = self.dbus_call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                   "org.freedesktop.DBus", "ListNames", None, "(as)")[0]
            for n in names:
                if n.startswith("org.mpris.MediaPlayer2.vlc"):
                    self.dbus_call(n, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player",
                                   "Pause")
                    log("TV off: paused", n)
        except GLib.Error as e:
            log("TV off: pause failed:", e.message)
        self.track_position()
        self.save_position()

    def ask_resume(self, idx, sp):
        m = self.items[idx]
        self.ask_idx = idx
        t = m["title"] + (f" ({m['year']})" if m["year"] else "")
        self.ask_label.set_text(f"{t}\n\nYou stopped at {hms(sp['pos'])} of {hms(sp['length'])}")
        self.btn_resume.set_label(f"Resume from {hms(sp['pos'])}")
        self.ask_box.show()
        self.btn_resume.grab_focus()

    def answer(self, resume):
        idx, self.ask_idx = self.ask_idx, None
        self.ask_box.hide()
        self.tree.grab_focus()
        if idx is None:
            return
        path = self.items[idx]["path"]
        if resume:
            self.play(idx, start=self.positions[path]["pos"])
        else:
            self.positions.pop(path, None)
            self.db.set_position(path, None, None)
            self.play(idx, start=0)

    def cancel_ask(self):
        self.ask_idx = None
        self.ask_box.hide()
        self.tree.grab_focus()

    def back(self, region):
        if self.deleting and not self.query and region in ("kb", "list"):
            self.end_delete()
            return
        if self.renaming and not self.query and region in ("kb", "list"):
            self.end_rename()
            return
        if (self.sel_actor or self.sel_series) and self.nav_stack:
            self.restore(self.nav_stack.pop())
        elif self.sel_series:
            self.sel_series = None
            self.refresh()
            self.tree.grab_focus()
        elif self.sel_actor:
            self.sel_actor, self.query = None, self.saved_query
            self.refresh()
            self.tree.grab_focus()
        elif region == "cast":
            self.tree.grab_focus()
        elif region != "kb":
            self.focus_kb()
        elif self.query:
            self.delete_char()

    # ------------------------------------------------------------- navigation
    def focus_kb(self):
        (self.last_kb or self.kb_cells[0][0]).grab_focus()

    def region(self, w):
        if w in self.rate_buttons:
            return "rate"
        if w in self.ask_buttons:
            return "ask"
        if w in self.kb_pos:
            return "kb"
        if w in self.top_buttons:
            return "top"
        if w is self.tree:
            return "list"
        if w in self.cast_buttons:
            return "cast"
        return None

    def move_list(self, step, held=False):
        """One row per press. Only a button held down speeds up, after about a second;
        quick separate presses always move one row each."""
        n = len(self.rows)
        if not n:
            return False
        now = time.monotonic()
        self.move_n = self.move_n + 1 if held and now - self.move_t < 0.6 else 0
        self.move_t = now
        fast = 1 if self.move_n < 8 else min(10, 2 ** ((self.move_n - 8) // 3 + 1))
        i = self.cursor_index() or 0
        j = i + step * fast
        if j < 0:
            return False
        j = min(j, n - 1)
        self.tree.set_cursor(Gtk.TreePath(j), None, False)
        self.keep_visible(j)
        return True

    def keep_visible(self, j, margin=3):
        """Scroll so the highlighted row has `margin` rows showing below it when moving
        down and above it when moving up (fewer only at the ends of the list)."""
        path = Gtk.TreePath(j)
        rect = self.tree.get_background_area(path, None)
        h = rect.height
        if h <= 0:                                   # not laid out yet
            self.tree.scroll_to_cell(path, None, False, 0, 0)
            return
        _x, y = self.tree.convert_bin_window_to_tree_coords(0, rect.y)
        adj = self.list_sw.get_vadjustment()
        top, page = adj.get_value(), adj.get_page_size()
        want = top
        if y + h * (margin + 1) > top + page:
            want = y + h * (margin + 1) - page
        if y - h * margin < want:
            want = y - h * margin
        want = max(adj.get_lower(), min(want, adj.get_upper() - page))
        if want != top:
            adj.set_value(want)

    def nav(self, k, held=False):
        w = self.win.get_focus()
        reg = self.region(w)
        if reg is None:
            self.focus_kb()
            return
        if k == "OK":
            if reg == "list":
                self.activate_row()
            else:
                w.clicked()
            return
        if reg == "rate" or self.rate_idx is not None:
            if reg != "rate":
                self.rate_buttons[2].grab_focus()
            elif k == "BACK":
                self.answer_rating(None)
            elif k == "OK":
                w.clicked()
            elif k in ("LEFT", "RIGHT"):
                i = self.rate_buttons.index(w) + (1 if k == "RIGHT" else -1)
                self.rate_buttons[max(0, min(len(self.rate_buttons) - 1, i))].grab_focus()
            return
        if reg == "ask" or self.ask_idx is not None:
            if reg != "ask":
                self.btn_resume.grab_focus()
            elif k == "BACK":
                self.cancel_ask()
            elif k == "OK":
                w.clicked()
            elif k in ("LEFT", "RIGHT", "UP", "DOWN"):
                self.ask_buttons[1 if k in ("RIGHT", "DOWN") else 0].grab_focus()
            return
        if k == "BACK":
            self.back(reg)
            return
        if reg == "kb" and w is self.btn_dated and k in ("LEFT", "RIGHT"):
            self.step_shelf(-1 if k == "LEFT" else 1)
            return
        if reg == "kb":
            r, c = self.kb_pos[w]
            dr, dc = {"UP": (-1, 0), "DOWN": (1, 0), "LEFT": (0, -1), "RIGHT": (0, 1)}[k]
            if dr:
                if r + dr < 0:
                    self.top_buttons[min(c * len(self.top_buttons) // COLS,
                                         len(self.top_buttons) - 1)].grab_focus()
                    return
                r = min(r + dr, len(self.kb_cells) - 1)
            else:
                while 0 <= c + dc < COLS and self.kb_cells[r][c + dc] is w:
                    c += dc
                if not 0 <= c + dc < COLS:
                    if dc > 0:
                        self.last_kb = w
                        self.tree.grab_focus()
                    return
                c += dc
            nb = self.kb_cells[r][c]
            self.last_kb = nb
            nb.grab_focus()
        elif reg == "top":
            i = self.top_buttons.index(w)
            if k == "DOWN":
                # straight down: the details panel under the right-hand buttons,
                # the list under the middle, the keyboard under the left
                x = self.center_x(w)
                lx = self.center_x(self.tree, edge=-1)
                rx = self.center_x(self.tree, edge=1)
                if x > rx and self.cast_buttons:
                    self.cast_buttons[0].grab_focus()
                elif lx <= x <= rx and self.rows:
                    self.tree.grab_focus()
                else:
                    self.focus_kb()
            elif k in ("LEFT", "RIGHT"):
                i = max(0, min(len(self.top_buttons) - 1, i + (1 if k == "RIGHT" else -1)))
                self.top_buttons[i].grab_focus()
        elif reg == "list":
            if k in ("UP", "DOWN"):
                if not self.move_list(-1 if k == "UP" else 1, held) and k == "UP":
                    self.btn_actor.grab_focus()
            elif k == "LEFT":
                self.focus_kb()
            elif k == "RIGHT" and self.cast_buttons:
                self.cast_buttons[0].grab_focus()
        elif reg == "cast":
            i = self.cast_buttons.index(w)
            if k == "LEFT":
                self.tree.grab_focus()
            elif k in ("UP", "DOWN"):
                i += -1 if k == "UP" else 1
                if 0 <= i < len(self.cast_buttons):
                    self.cast_buttons[i].grab_focus()
                elif i < 0:                     # up from the top: the buttons above it
                    x = self.center_x(w)
                    min(self.top_buttons, key=lambda b: abs(self.center_x(b) - x)).grab_focus()

    def center_x(self, w, edge=0):
        """A widget's centre (or left/right edge, edge=-1/1) across the window."""
        a = w.get_allocation()
        pos = w.translate_coordinates(self.win, 0, 0)
        x0 = pos[0] if pos else a.x
        return x0 + (0 if edge < 0 else a.width if edge > 0 else a.width / 2)

    def on_key(self, _w, ev):
        name = Gdk.keyval_name(ev.keyval) or ""
        ctrl = ev.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK)
        nav = {"Up": "UP", "Down": "DOWN", "Left": "LEFT", "Right": "RIGHT",
               "Return": "OK", "KP_Enter": "OK", "space": None}
        if self.rate_idx is not None:
            if name == "Escape":
                self.answer_rating(None)
            elif name in ("Left", "Right", "Return", "KP_Enter"):
                self.nav({"Left": "LEFT", "Right": "RIGHT"}.get(name, "OK"))
            return True
        if name == "Escape":
            if self.ask_idx is not None:
                self.cancel_ask()
            else:
                self.hide_menu()
            return True
        if self.ask_idx is not None and name in ("Up", "Down", "Left", "Right", "Return", "KP_Enter"):
            self.nav({"Up": "UP", "Down": "DOWN", "Left": "LEFT", "Right": "RIGHT"}.get(name, "OK"))
            return True
        if self.ask_idx is not None:
            return True
        if name in ("BackSpace",):
            self.delete_char()
            return True
        if name in ("Page_Up", "Page_Down") and self.region(self.win.get_focus()) == "list":
            for _ in range(10):
                self.move_t = 0
                self.move_list(-1 if name == "Page_Up" else 1)
            return True
        if name in nav and nav[name]:
            self.nav(nav[name])
            return True
        ch = chr(Gdk.keyval_to_unicode(ev.keyval) or 0)
        if not ctrl and ch and (ch.isalnum() or ch in " '-&.,:!?^"):
            self.type_char(ch)
            return True
        return False

    # ------------------------------------------------------------- control socket
    def start_server(self):
        try:
            os.unlink(SOCK)
        except FileNotFoundError:
            pass
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(SOCK)
        os.chmod(SOCK, 0o600)
        self.srv.listen(8)
        GLib.io_add_watch(self.srv.fileno(), GLib.IO_IN, self.on_conn)

    def on_conn(self, *_):
        try:
            c, _ = self.srv.accept()
            c.settimeout(1)
            cmd = c.recv(256).decode(errors="replace").strip()
            c.sendall((self.command(cmd) + "\n").encode())
            c.close()
        except OSError:
            pass
        return True

    def state(self):
        return "playing" if self.player is not None else ("visible" if self.visible else "hidden")

    def command(self, cmd):
        parts = cmd.split()
        if not parts:
            return "error"
        op = parts[0]
        if op == "status":
            return self.state()
        if op == "show":
            self.show_menu()
            return self.state()
        if op == "hide":
            self.hide_menu()
            return self.state()
        if op == "quit":
            GLib.idle_add(Gtk.main_quit)
            return "ok"
        if op == "play" and len(parts) >= 3:        # play <start-seconds> <path>
            path = cmd.split(None, 2)[2]
            idx = next((i for i, m in enumerate(self.items) if m["path"] == path), None)
            if idx is None or self.player is not None:
                return "error"
            self.play(idx, start=float(parts[1]))
            return self.state()
        if op == "rescan":
            self.rescan()
            return "ok"
        if op == "key" and len(parts) in (2, 3) and parts[1] in ("UP", "DOWN", "LEFT", "RIGHT", "OK", "BACK"):
            if self.cursor_timer is not None:           # remote in use: pointer away now
                GLib.source_remove(self.cursor_timer)
                self.hide_cursor()
            if self.visible and self.player is None:
                self.nav(parts[1], held=parts[2:] == ["hold"])
            return self.state()
        if op == "trigger" and len(parts) == 2 and parts[1] == "tv_off":
            if self.cfg["pause_tv_off"]:
                self.pause_for_tv_off()
            return self.state()
        if op == "trigger" and len(parts) == 2:
            if self.player is None and self.cfg["reopen"].get(parts[1], False):
                log("reopen:", parts[1])
                if self.visible:
                    self.win.present()
                else:
                    self.show_menu()
            return self.state()
        return "error"


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        return 0
    os.makedirs(RUNTIME, exist_ok=True)
    lockf = open(LOCK, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # already running: hand the request to it
        for _ in range(10):
            try:
                print(send("quit" if "--quit" in args else ("status" if "--hidden" in args else "show")))
                return 0
            except OSError:
                time.sleep(0.5)
        print("Popcorn Pi is starting up; try again in a moment.", file=sys.stderr)
        return 1
    if "--quit" in args:
        print("not running")
        return 0
    PopcornPi(start_hidden="--hidden" in args)
    Gtk.main()
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
