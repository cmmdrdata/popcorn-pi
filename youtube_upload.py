#!/usr/bin/python3 -I
"""Popcorn Pi -> YouTube: upload home movies to your own channel, as Private videos.

    youtube_upload.py --auth              sign in once (prints a Google link to open)
    youtube_upload.py --queue VIDEO...    add home movies to the upload queue, start uploading
    youtube_upload.py --worker            upload everything queued (one at a time)
    youtube_upload.py --status            list what's queued, uploading, done or failed

Needs an OAuth "Desktop app" client from Google Cloud Console (YouTube Data API v3
enabled), saved as ~/.config/popcorn-pi/youtube_client.json. Signing in saves a token
in ~/.config/popcorn-pi/youtube_token.json (only readable by you).

Videos are uploaded Private, titled with the file's name ("Chloe Zero to hero dance
(2016-03-01)"). YouTube allows about 6 uploads a day on the free quota: when it's used up,
the rest wait and the worker carries on the next day (cron). A video is uploaded once:
it's remembered by size and date, so renaming it later doesn't upload it again.
State: ~/.local/share/popcorn-pi/youtube.json. Log: ~/youtube_uploads.txt
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
CONF = os.path.join(HOME, ".config", "popcorn-pi")
CLIENT = os.path.join(CONF, "youtube_client.json")
TOKEN = os.path.join(CONF, "youtube_token.json")
STATE = os.path.join(HOME, ".local", "share", "popcorn-pi", "youtube.json")
LOG = os.path.join(HOME, "youtube_uploads.txt")
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
CHUNK = 8 * 1024 * 1024
DATE = re.compile(r"\((\d{4}-\d{2}-\d{2})\)|(\d{4})[_-]?(\d{2})[_-]?(\d{2})")


def log(*a):
    line = time.strftime("%F %T ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    try:
        with open(LOG, "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def video_key(path):
    """Same file, even after a rename: its size and modification time."""
    st = os.stat(path)
    return "%d-%d" % (st.st_size, int(st.st_mtime))


# ------------------------------------------------------------- state (shared with the menu)
class State:
    def __enter__(self):
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        self.lock = open(STATE + ".lock", "w")
        fcntl.lockf(self.lock, fcntl.LOCK_EX)
        try:
            with open(STATE) as fh:
                self.data = json.load(fh)
        except (OSError, ValueError):
            self.data = {}
        return self.data

    def __exit__(self, *exc):
        tmp = STATE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.data, fh, indent=1)
        os.replace(tmp, STATE)
        self.lock.close()


def read_state():
    try:
        with open(STATE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def set_entry(key, **kw):
    with State() as s:
        s.setdefault(key, {}).update(kw, ts=time.time())


# ------------------------------------------------------------- Google sign-in
def credentials():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if not os.path.exists(TOKEN):
        return None
    creds = Credentials.from_authorized_user_file(TOKEN, SCOPES)
    if not creds.valid and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        save_token(creds)
    return creds if creds.valid else None


def save_token(creds):
    os.makedirs(CONF, exist_ok=True)
    fd = os.open(TOKEN + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(creds.to_json())
    os.replace(TOKEN + ".tmp", TOKEN)


def auth(port):
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not os.path.exists(CLIENT):
        sys.exit("First save the OAuth client file from Google Cloud Console as " + CLIENT)
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT, SCOPES)
    print("Open this link in a browser on a computer with an SSH tunnel to port %d of the Pi\n"
          "(ssh -L %d:localhost:%d pi@<the Pi>), sign in and allow uploads:\n" % (port, port, port),
          flush=True)
    creds = flow.run_local_server(host="localhost", port=port, open_browser=False,
                                  authorization_prompt_message="{url}\n",
                                  success_message="Popcorn Pi can now upload to YouTube. "
                                                  "You can close this tab.")
    save_token(creds)
    print("Signed in; token saved to", TOKEN)


# ------------------------------------------------------------- uploading
def title_and_description(path):
    name = os.path.splitext(os.path.basename(path))[0]
    m = DATE.search(name)
    day = (m.group(1) or "%s-%s-%s" % (m.group(2), m.group(3), m.group(4))) if m else None
    desc = "Home movie%s. Uploaded from Popcorn Pi." % (", recorded " + day if day else "")
    return name[:100], desc


def upload_one(youtube, key, path):
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    title, desc = title_and_description(path)
    body = {"snippet": {"title": title, "description": desc, "categoryId": "22"},
            "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False}}
    media = MediaFileUpload(path, chunksize=CHUNK, resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    set_entry(key, state="uploading", progress=0, path=path, title=title)
    log("uploading", path)
    resp, last, tries = None, -1, 0
    while resp is None:
        try:
            status, resp = req.next_chunk()
            tries = 0
            if status:
                pct = int(status.progress() * 100)
                if pct != last:
                    set_entry(key, progress=pct)
                    last = pct
        except HttpError as e:
            reason = str(e)
            if e.resp.status in (403, 429) and ("quota" in reason.lower() or "uploadLimit" in reason):
                set_entry(key, state="queued", progress=0, note="YouTube's daily limit: tomorrow")
                log("daily limit reached; waiting:", path)
                return "quota"
            if e.resp.status in (500, 502, 503, 504) and tries < 5:
                tries += 1
                time.sleep(10 * tries)
                continue
            raise
        except (OSError, ConnectionError) as e:            # network blip: retry the chunk
            if tries >= 5:
                raise
            tries += 1
            log("network trouble (%s), retrying" % e)
            time.sleep(10 * tries)
    vid = resp["id"]
    set_entry(key, state="done", progress=100, id=vid, path=path, title=title,
              uploaded=time.strftime("%F"), note="")
    log("done", path, "-> https://youtu.be/" + vid, "(private)")
    return "done"


def worker():
    lock = open(STATE + ".worker", "w")
    try:
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return                                            # one is already running
    from googleapiclient.discovery import build
    creds = credentials()
    if creds is None:
        log("not signed in: run youtube_upload.py --auth")
        return
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    while True:
        todo = sorted(((v.get("queued_at", 0), k, v) for k, v in read_state().items()
                       if v.get("state") in ("queued", "uploading")), key=lambda x: x[0])
        if not todo:
            return
        _t, key, entry = todo[0]
        path = entry.get("path")
        if not path or not os.path.exists(path):
            set_entry(key, state="failed", error="file not found")
            continue
        try:
            if upload_one(youtube, key, path) == "quota":
                return
        except Exception as e:                           # noqa: BLE001 - note it, go on
            set_entry(key, state="failed", error=str(e)[:300])
            log("failed", path, e)


def queue(paths):
    added = 0
    with State() as s:
        for p in paths:
            p = os.path.abspath(p)
            if not os.path.isfile(p):
                print("not a file:", p)
                continue
            k = video_key(p)
            e = s.get(k, {})
            if e.get("state") in ("done", "queued", "uploading"):
                print("already %s: %s" % (e["state"], p))
                continue
            s[k] = {"state": "queued", "path": p, "progress": 0, "queued_at": time.time(),
                    "ts": time.time()}
            added += 1
    if added:
        log("queued %d video(s)" % added)
    subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "--worker"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def status():
    for k, v in sorted(read_state().items(), key=lambda kv: kv[1].get("ts", 0)):
        extra = v.get("id") and "https://youtu.be/" + v["id"] or v.get("error") or v.get("note") or ""
        print("%-9s %3s%%  %s  %s" % (v.get("state"), v.get("progress", 0),
                                      os.path.basename(v.get("path", "?")), extra))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--auth", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--queue", nargs="+", metavar="VIDEO")
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if a.auth:
        auth(a.port)
    elif a.queue:
        queue(a.queue)
    elif a.worker:
        worker()
    else:
        status()


if __name__ == "__main__":
    main()
