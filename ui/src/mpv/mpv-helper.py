#!/usr/bin/env python3
"""
Starfleet mpv helper: plays an episode in mpv when you press play in the browser (Linux).

Install or update it from Starfleet: Settings, "mpv Helper", Copy install command (install.sh).

It answers only this computer, and only pages of the Starfleet servers in its config (the address
the install command came from; run it from another address to add that one). It plays only files of
those servers: straight from the network share when this computer has it mounted and the file is
there, else streamed from the server. The share needs no setting: the network folders mounted here
are tried, at most SHARE_TIMEOUT seconds, so one that hangs costs a short wait and then streams.

An episode watched to 90 % is marked watched in Starfleet when mpv closes, or when the next one
takes its place (its position is followed through mpv's own socket). A mark that cannot be sent is
kept on disk, with the time it was watched, and sent once the server answers.

While the intro or outro of an anime plays, Tab skips it (Starfleet has the times from AniSkip, when
they fit this file). Outside them Tab does what it always did.
"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

VERSION = "2.1"  # Settings compares this with the installed one: raise it with every change

PORT = 19450
CONFIG = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "starfleet", "mpv-helper.json")
UNSENT = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "starfleet", "mpv-unsent.json")
SEND_AGAIN = 60.0
SHARE_TIMEOUT = 2.0
SHARE_TYPES = ("cifs", "smb3", "nfs", "nfs4", "fuse.sshfs", "fuse.rclone")
SAME_AGAIN = 3.0  # a second click on the same episode within this is ignored
STARTED = 2.0  # mpv still running after this: it plays
WATCHED = 90.0  # as in the Android app
SKIP_KEY = "TAB"
SKIP_SHOWN = 8000  # ms the offer stays on the picture; the key works until the intro is over
MAX_BODY = 64 * 1024


def log(*parts):
    print(*parts, flush=True)


# ── Config: {"servers": ["http://192.168.1.77:8888"], "media": "/folder"} ──────


def load_config(path=None):
    try:
        with open(path or CONFIG, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    servers = [s for s in (server_of(x) for x in c.get("servers") or []) if s]
    return {**c, "servers": servers}


def save_config(c, path=None):
    path = path or CONFIG
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".new", "w", encoding="utf-8") as f:
        json.dump(c, f, indent=1)
    os.replace(path + ".new", path)


def server_of(address):
    """'http://host:port' as a browser writes an origin, or None."""
    try:
        u = urlsplit(str(address).strip())
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        return None
    usual = {"http": 80, "https": 443}[u.scheme]
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return f"{u.scheme}://{host}" + (f":{port}" if port and port != usual else "")


# ── The file: on a share of this computer, or streamed ─────────────────────────


def media_path(url, servers):
    """'media/anime/…' for a media address of a known server, else None."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20]", url) or server_of(url) not in servers:
        return None
    path = urlsplit(url).path
    if not path.startswith("/files/"):
        return None
    parts = unquote(path[len("/files/"):]).split("/")
    if any(p in ("", ".", "..") or "\x00" in p for p in parts):
        return None
    return "/".join(parts)


def network_folders(mounts="/proc/self/mounts"):
    out = []
    try:
        with open(mounts, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                fields = line.split()
                if len(fields) > 2 and fields[2] in SHARE_TYPES:
                    out.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[1]))
    except OSError:
        pass
    return out


def look_for(rel, folders):
    """(file, folder) of the first folder holding it: the share may start at the server's /data or
    one level below (its media folder)."""
    below = rel.split("/", 1)[1] if "/" in rel else rel
    for folder in folders:
        for part in (below, rel):
            file = os.path.join(folder, part)
            try:
                if os.path.isfile(file):
                    with open(file, "rb") as f:
                        if f.read(4096):
                            return file, folder
            except OSError:
                continue
    return None


class Shares:
    """Asks the shares in a thread of its own: one that hangs can only be left, not stopped."""

    def __init__(self):
        self.busy = None
        self.found = None  # the folder the last file came from

    def find(self, rel, media=None, folders=network_folders, timeout=None):
        if self.busy is not None and self.busy.is_alive():
            log("[share] still hanging: streaming")
            return None
        answer = []
        first = [d for d in (media, self.found) if d]

        def ask():
            dirs = first + [d for d in folders() if d not in first]
            answer.append(look_for(rel, dirs))

        self.busy = threading.Thread(target=ask, daemon=True)
        self.busy.start()
        self.busy.join(SHARE_TIMEOUT if timeout is None else timeout)
        if not answer:
            log("[share] no answer in time: streaming")
            return None
        if answer[0] is None:
            return None
        file, self.found = answer[0]
        return file


# ── mpv ────────────────────────────────────────────────────────────────────────


def screen_env(env=None, saved=None):
    """The environment with a screen in it. The helper may start before the desktop: then its own
    has none, and the user's session manager, or the socket itself, knows."""
    env = dict(os.environ if env is None else env)
    names = ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY")
    if not (env.get("WAYLAND_DISPLAY") or env.get("DISPLAY")):
        try:
            said = subprocess.run(["systemctl", "--user", "show-environment"], timeout=3,
                                  capture_output=True, text=True, check=False).stdout
            env.update(x.split("=", 1) for x in said.splitlines() if x.split("=", 1)[0] in names)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if not (env.get("WAYLAND_DISPLAY") or env.get("DISPLAY")):
        env.update({k: v for k, v in (saved or {}).items() if k in names and v})
    return env


class Player:
    """One mpv at a time: a new episode replaces the one playing."""

    def __init__(self, shares=None):
        self.lock = threading.Lock()
        self.shares = shares or Shares()
        self.proc = None
        self.last = (None, 0.0)

    def play(self, url, rel, config, episode):
        """→ (ok, details)."""
        with self.lock:
            now = time.monotonic()
            if url == self.last[0] and now - self.last[1] < SAME_AGAIN:
                return True, {"played": "already"}
            self.last = (url, now)
            self.stop()
            file = self.shares.find(rel, config.get("media"))
            env = screen_env(saved=config.get("screen"))
            if file:
                ok, error = self.start(file, env, episode)
                if ok:
                    return True, {"played": "share"}
                log(f"[mpv] the share's file did not play ({error}): streaming")
            ok, error = self.start(url, env, episode)
            return ok, {"played": "stream"} if ok else {"error": "mpv_failed", "detail": error}

    def stop(self):
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def start(self, target, env, episode):
        folder = tempfile.mkdtemp(prefix="starfleet-mpv-") if episode else None
        args = ["mpv", "--force-window=yes", "--ytdl=no", "--term-status-msg="]
        if folder:
            args.append(f"--input-ipc-server={folder}/socket")
        # after "--" nothing is read as an option
        out = tempfile.TemporaryFile()  # a pipe nobody reads fills up and stops mpv
        try:
            self.proc = subprocess.Popen([*args, "--", target], env=env, stdin=subprocess.DEVNULL,
                                         stdout=out, stderr=subprocess.STDOUT)
        except OSError as e:
            out.close()
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
            return False, str(e)
        log(f"[mpv] {target}")
        if folder:
            threading.Thread(target=self.follow, daemon=True,
                             args=(self.proc, folder, episode)).start()
        try:
            code = self.proc.wait(timeout=STARTED)
        except subprocess.TimeoutExpired:
            code = 0
        said = ""
        if code:
            out.seek(0)
            said = out.read()[-800:].decode("utf-8", "replace").strip()
            log(f"[mpv] failed, exit {code}: {said}")
        out.close()
        return code == 0, said

    def follow(self, proc, folder, episode):
        seen = furthest(proc, f"{folder}/socket", episode)
        proc.wait()
        shutil.rmtree(folder, ignore_errors=True)
        log(f"[mpv] closed at {seen:.0f}%")
        if seen >= WATCHED:
            marks.add(episode)


def furthest(proc, path, episode=None):
    """The furthest position (%) mpv reached, until it closes. Offers the skips on the way."""
    most, sock = 0.0, None
    try:
        end = time.monotonic() + 5
        while sock is None and time.monotonic() < end and proc.poll() is None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(path)
            except OSError:
                sock.close()
                sock = None
                time.sleep(0.1)
        if sock is None:
            return most

        def tell(*command):
            sock.sendall(json.dumps({"command": command}).encode() + b"\n")

        skips = Skips(tell, episode) if episode else None
        for i, name in enumerate(("percent-pos", "duration", "time-pos") if skips
                                 else ("percent-pos",), 1):
            tell("observe_property", i, name)
        with sock.makefile("rb") as lines:
            for line in lines:
                try:
                    said = json.loads(line)
                except ValueError:
                    continue
                if said.get("name") == "percent-pos" and isinstance(said.get("data"), int | float):
                    most = max(most, said["data"])
                elif skips:
                    most = max(most, skips.hear(said))
    except OSError:
        pass
    finally:
        if sock is not None:
            sock.close()
    return most


class Skips:
    """Offers to skip the intro and outro of the episode playing."""

    def __init__(self, tell, episode):
        self.tell, self.episode = tell, episode
        self.length = None
        self.times = []
        self.now = None  # the one playing
        # a key section of its own, on only during an intro or outro: the user's own Tab stays
        tell("define-section", "starfleet-skip", f"{SKIP_KEY} script-message starfleet-skip",
             "force")

    def ask(self):
        self.times = skip_times(self.episode, self.length)
        log(f"[skip] {len(self.times)} known for this file")

    def hear(self, said):
        """→ the position (%) a skip went to, else 0."""
        data = said.get("data")
        if said.get("name") == "duration" and self.length is None and data:
            self.length = data
            # in a thread: the film does not wait for the answer
            threading.Thread(target=self.ask, daemon=True).start()
        elif said.get("name") == "time-pos" and isinstance(data, int | float):
            # its last second is not worth a skip
            now = next((t for t in self.times if t["start"] <= data < t["end"] - 1), None)
            if now is not self.now:
                self.now = now
                if now:
                    self.tell("enable-section", "starfleet-skip")
                    self.tell("show-text", f"Skip {now['kind'].lower()}: {SKIP_KEY.title()}",
                              SKIP_SHOWN)
                else:
                    self.tell("disable-section", "starfleet-skip")
                    self.tell("show-text", "", 1)
        elif (said.get("event") == "client-message" and said.get("args") == ["starfleet-skip"]
                and self.now):
            self.tell("seek", self.now["end"], "absolute+exact")
            return 100.0 * self.now["end"] / self.length
        return 0.0


def graphql(server, token, query, variables):
    """Starfleet's answer. OSError or ValueError: none."""
    ask = urllib.request.Request(
        server + "/", data=json.dumps({"query": query, "variables": variables}).encode(),
        method="POST", headers={"Content-Type": "application/json",
                                "Authorization": f"Bearer {token}", "X-LCARS-Client": "mpv-helper"})
    try:
        with urllib.request.urlopen(ask, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:  # an error with an answer says why
        return json.loads(e.read())


def skip_times(episode, length):
    try:
        said = graphql(
            episode["server"], episode["token"],
            "query($showId: ID!, $season: Int, $episode: Int, $length: Float!) {"
            " skipTimes(showId: $showId, season: $season, episode: $episode, length: $length)"
            " { kind start end } }",
            {**{k: episode[k] for k in ("showId", "season", "episode")}, "length": length})
        return [{"kind": str(t["kind"]), "start": float(t["start"]), "end": float(t["end"])}
                for t in (said.get("data") or {}).get("skipTimes") or []]
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as e:
        log(f"[skip] not asked: {e}")
        return []


def report(mark):
    """Sends one watch: "marked", "refused" (Starfleet does not have the episode), or None."""
    try:
        said = graphql(
            mark["server"], mark["token"],
            "mutation($showId: ID!, $season: Int, $episode: Int, $watchedAt: DateTime) {"
            " addWatchEvent(showId: $showId, season: $season, episode: $episode,"
            ' watchedAt: $watchedAt, platform: "mpv-helper") { id } }',
            {k: mark[k] for k in ("showId", "season", "episode", "watchedAt")})
        if ((said.get("data") or {}).get("addWatchEvent") or {}).get("id"):
            return "marked"
        codes = [(e.get("extensions") or {}).get("code") for e in said.get("errors") or []]
        return "refused" if "WATCH_NOT_IN_LCARS" in codes else None
    except (OSError, ValueError, AttributeError):
        return None


class Marks:
    """The watches to send. On disk until Starfleet has them: the file is the user's alone (it
    holds the key the browser gave), and gone when nothing waits."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sending = threading.Lock()

    def waiting(self):
        try:
            with open(UNSENT, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def _write(self, marks):
        if not marks:
            if os.path.exists(UNSENT):
                os.unlink(UNSENT)
            return
        os.makedirs(os.path.dirname(UNSENT), exist_ok=True)
        with open(os.open(UNSENT + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w",
                  encoding="utf-8") as f:
            json.dump(marks, f)
        os.replace(UNSENT + ".new", UNSENT)

    def add(self, episode):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.lock:
            # a newer key replaces an older one that may have been refused
            old = [{**m, "token": episode["token"]} if m["server"] == episode["server"] else m
                   for m in self.waiting()]
            self._write([*old, {**episode, "watchedAt": at}])
        self.send()

    def send(self):
        with self.sending:
            for mark in self.waiting():
                said = report(mark)
                what = f"{mark['showId']} S{mark['season']}E{mark['episode']}"
                log(f"[watched] {what}: {said or 'not sent, kept for later'}")
                if said is None:
                    continue
                with self.lock:
                    key = ("showId", "season", "episode", "watchedAt")
                    self._write([m for m in self.waiting()
                                 if any(m[k] != mark[k] for k in key)])

    def keep_sending(self):
        while True:
            if self.waiting():
                self.send()
            time.sleep(SEND_AGAIN)


marks = Marks()


# ── The door: this computer, Starfleet's own pages ─────────────────────────────


class Handler(BaseHTTPRequestHandler):
    player = Player()
    timeout = 10

    def allowed(self):
        """A browser always names the page a request comes from, and a page cannot change it."""
        return self.headers.get("Origin") in load_config()["servers"]

    def do_OPTIONS(self):
        self.answer(200, {})  # says nothing: the request itself is checked

    def do_GET(self):
        if self.path != "/status":
            return self.answer(404, {"error": "unknown"})
        if not self.allowed():
            return self.answer(403, {"error": "origin"})
        folder = self.player.shares.found or load_config().get("media")
        return self.answer(200, {"version": VERSION, "share": folder,
                                 "mpv": shutil.which("mpv") is not None})

    def do_POST(self):
        if self.path != "/play":
            return self.answer(404, {"error": "unknown"})
        if not self.allowed():
            log(f"[refused] from {self.headers.get('Origin')}")
            return self.answer(403, {"error": "origin"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= MAX_BODY:
                raise ValueError
            asked = json.loads(self.rfile.read(size))
            url = asked["url"]
        except (ValueError, KeyError, TypeError):
            return self.answer(400, {"error": "request"})
        config = load_config()
        rel = media_path(url, config["servers"])
        if rel is None:
            return self.answer(400, {"error": "address"})
        episode = None
        server = server_of(asked.get("lcarsBase") or "")
        if asked.get("showId") and asked.get("token") and server in config["servers"]:
            episode = {"showId": asked["showId"], "season": asked.get("season"),
                       "episode": asked.get("episode"), "token": asked["token"], "server": server}
        ok, details = self.player.play(url, rel, config, episode)
        return self.answer(200 if ok else 502, details)

    def answer(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def configure(args):
    """install.sh: `--add-server ADDRESS [--media FOLDER]`; what is there already is kept."""
    c = load_config()
    server = server_of(args[1]) if len(args) > 1 else None
    if server is None:
        sys.exit("not a Starfleet address")
    if server not in c["servers"]:
        c["servers"].append(server)
    if "--media" in args[2:]:
        c["media"] = os.path.abspath(os.path.expanduser(args[args.index("--media") + 1]))
    c["screen"] = {k: os.environ[k] for k in ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY")
                   if os.environ.get(k)} or c.get("screen", {})
    save_config(c)


def main():
    if sys.argv[1:2] == ["--add-server"]:
        return configure(sys.argv[1:])
    if sys.argv[1:2] == ["--version"]:
        return print(VERSION)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    door = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    door.daemon_threads = True
    known = ", ".join(load_config()["servers"]) or "none yet: run the install command from Settings"
    log(f"Starfleet mpv helper {VERSION}, port {PORT}, for {known}")
    threading.Thread(target=marks.keep_sending, daemon=True).start()
    door.serve_forever()


if __name__ == "__main__":
    main()
