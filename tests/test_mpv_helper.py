"""The mpv helper (ui/src/mpv, 2.0, user 2026-12-30): who may ask, what it plays, and its installer.
mpv and systemctl are small stand-ins; nothing outside the test's own folder is touched."""

import http.client
import importlib.util
import json
import os
import subprocess
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parent.parent / "ui" / "src"
HERE = "http://192.168.1.77:8888"
FILE = "media/anime/A Show {tvdb-1}/A Show - S01E01 [1080p].mkv"
URL = HERE + "/files/media/anime/A%20Show%20%7Btvdb-1%7D/A%20Show%20-%20S01E01%20%5B1080p%5D.mkv"


def _program(path, text):
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)


@pytest.fixture
def h(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("mpv_helper", UI / "mpv" / "mpv-helper.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.CONFIG = str(tmp_path / "conf" / "mpv-helper.json")
    m.save_config({"servers": [HERE]})
    m.UNSENT = str(tmp_path / "data" / "mpv-unsent.json")
    m.STARTED = 0.3
    (tmp_path / "bin").mkdir()
    _program(tmp_path / "bin" / "mpv",
             f'for a in "$@"; do echo "$a"; done >> {tmp_path}/played\n'
             f'[ -e {tmp_path}/fail ] && rm {tmp_path}/fail && echo broken && exit 2\n'
             'exec sleep 5\n')
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    m.played = lambda: (tmp_path / "played").read_text().splitlines()
    m.network_folders = lambda: []
    m.Handler.player = m.Player(m.Shares())
    m.Handler.player.shares.find = partial(
        m.Shares.find, m.Handler.player.shares, folders=lambda: m.network_folders())
    m.door = ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
    threading.Thread(target=m.door.serve_forever, daemon=True).start()
    yield m
    m.door.shutdown()
    m.Handler.player.stop()


def _ask(h, method, path, body=None, origin=HERE):
    c = http.client.HTTPConnection("127.0.0.1", h.door.server_address[1], timeout=10)
    c.request(method, path, json.dumps(body) if body is not None else None,
              {"Origin": origin} if origin else {})
    r = c.getresponse()
    return r.status, json.loads(r.read())


@pytest.mark.parametrize("origin", ["http://evil.example", "http://192.168.1.77", "null", None])
def test_only_starfleets_own_pages_are_answered(h, tmp_path, origin):
    assert _ask(h, "GET", "/status", origin=origin) == (403, {"error": "origin"})
    assert _ask(h, "POST", "/play", {"url": URL}, origin=origin) == (403, {"error": "origin"})
    assert not (tmp_path / "played").exists()


@pytest.mark.parametrize("url", [
    "--script=/tmp/x.lua", "file:///etc/passwd", "http://evil.example/files/a.mkv",
    HERE + "/ui/index.html", HERE + "/files/../secret", HERE + "/files/media/%2e%2e/%2e%2e/etc/x",
    HERE + "@evil.example/files/a.mkv", "edl://" + URL, HERE + "/files/a b.mkv", None, 5])
def test_only_starfleets_media_files_are_played(h, tmp_path, url):
    assert _ask(h, "POST", "/play", {"url": url})[0] == 400
    assert not (tmp_path / "played").exists()


def test_only_this_computer_is_listened_to():
    text = (UI / "mpv" / "mpv-helper.py").read_text()
    assert 'ThreadingHTTPServer(("127.0.0.1", PORT)' in text and "0.0.0.0" not in text


@pytest.mark.parametrize("below", [True, False])
def test_the_file_of_the_share_is_played_when_it_is_there(h, tmp_path, below):
    """The share may be the server's media folder or the one above it."""
    file = tmp_path / "share" / (FILE.split("/", 1)[1] if below else FILE)
    file.parent.mkdir(parents=True)
    file.write_bytes(b"video")
    h.network_folders = lambda: [str(tmp_path / "other"), str(tmp_path / "share")]
    assert _ask(h, "POST", "/play", {"url": URL}) == (200, {"played": "share"})
    assert h.played()[-2:] == ["--", str(file)]
    assert _ask(h, "GET", "/status")[1]["share"] == str(tmp_path / "share")


def test_without_the_share_it_streams(h):
    assert _ask(h, "POST", "/play", {"url": URL}) == (200, {"played": "stream"})
    assert h.played()[-2:] == ["--", URL]


def test_a_share_that_hangs_is_left_after_the_wait_and_not_asked_again_meanwhile(h):
    hung = threading.Event()
    h.network_folders = lambda: hung.wait(20) and []
    h.SHARE_TIMEOUT = 0.3
    before = time.monotonic()
    assert _ask(h, "POST", "/play", {"url": URL}) == (200, {"played": "stream"})
    assert time.monotonic() - before < 3
    assert h.Handler.player.shares.find(FILE) is None
    hung.set()


def test_a_share_file_mpv_cannot_play_is_streamed(h, tmp_path):
    file = tmp_path / FILE
    file.parent.mkdir(parents=True)
    file.write_bytes(b"broken")
    (tmp_path / "fail").touch()
    h.network_folders = lambda: [str(tmp_path)]
    assert _ask(h, "POST", "/play", {"url": URL}) == (200, {"played": "stream"})
    assert [x for x in h.played() if not x.startswith("--")] == [str(file), URL]


def test_mpv_failing_is_said(h, tmp_path):
    (tmp_path / "fail").touch()
    code, said = _ask(h, "POST", "/play", {"url": URL})
    assert (code, said["error"], said["detail"]) == (502, "mpv_failed", "broken")


def _close(h):
    """mpv closes, and the thread that followed it is done."""
    h.Handler.player.proc.kill()
    for t in threading.enumerate():
        if "follow" in t.name:
            t.join(10)


EPISODE = {"url": URL, "showId": "s-1", "season": 1, "episode": 2, "token": "t", "lcarsBase": HERE}


@pytest.mark.parametrize("seen, sent", [(95.0, 1), (60.0, 0)])
def test_an_episode_seen_to_the_end_is_reported_to_that_server_only(h, monkeypatch, seen, sent):
    told = []
    monkeypatch.setattr(h, "furthest", lambda proc, path, episode: seen)
    monkeypatch.setattr(h, "report", lambda mark: told.append(mark) or "marked")
    _ask(h, "POST", "/play", EPISODE)
    _close(h)
    assert len(told) == sent
    if sent:
        assert (told[0]["server"], told[0]["episode"]) == (HERE, 2)
    h.Handler.player.last = (None, 0.0)
    _ask(h, "POST", "/play", {**EPISODE, "lcarsBase": "http://evil.example"})  # no key goes there
    _close(h)
    assert len(told) == sent


def test_starting_the_next_one_reports_the_one_it_replaces(h, monkeypatch):
    told = []
    monkeypatch.setattr(h, "furthest", lambda proc, path, episode: 95.0)
    monkeypatch.setattr(h, "report", lambda mark: told.append(mark["episode"]) or "marked")
    _ask(h, "POST", "/play", EPISODE)
    _ask(h, "POST", "/play", {**EPISODE, "url": URL.replace("S01E01", "S01E03"), "episode": 3})
    _close(h)
    assert sorted(told) == [2, 3]


def test_a_mark_that_cannot_be_sent_is_kept_with_its_time_and_sent_later(h, monkeypatch):
    answers = [None, "marked", "refused"]
    sent = []
    monkeypatch.setattr(h, "report", lambda mark: sent.append(dict(mark)) or answers.pop(0))
    e = {"showId": "s-1", "season": 1, "server": HERE}
    h.marks.add({**e, "episode": 1, "token": "old"})
    assert [m["episode"] for m in h.marks.waiting()] == [1]
    assert os.stat(h.UNSENT).st_mode & 0o077 == 0  # it holds a key: the user's alone
    at = h.marks.waiting()[0]["watchedAt"]
    h.marks.add({**e, "episode": 2, "token": "new"})  # refused for good: dropped too
    assert not os.path.exists(h.UNSENT)
    assert [(m["episode"], m["token"]) for m in sent] == [(1, "old"), (1, "new"), (2, "new")]
    assert sent[1]["watchedAt"] == at


def test_network_folders_are_read_from_the_system(h, tmp_path):
    spec = importlib.util.spec_from_file_location("again", UI / "mpv" / "mpv-helper.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    (tmp_path / "mounts").write_text(
        "/dev/sda1 / ext4 rw 0 0\n//nas/medias /home/me/my\\040medias cifs rw 0 0\n"
        "nas:/x /mnt/x nfs4 rw 0 0\n")
    assert m.network_folders(str(tmp_path / "mounts")) == ["/home/me/my medias", "/mnt/x"]


def test_the_installer_installs_updates_adds_an_address_and_removes(tmp_path):
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    (tmp_path / "www").mkdir()
    (tmp_path / "www" / "ui").symlink_to(UI)
    web = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(tmp_path / "www")))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    here = f"http://127.0.0.1:{web.server_address[1]}"
    (tmp_path / "bin").mkdir()
    _program(tmp_path / "bin" / "systemctl", f'echo "$@" >> {tmp_path}/systemctl\n')
    _program(tmp_path / "bin" / "mpv", "exit 0\n")
    # the answer of the installed helper is not waited for: its port may be in use on this computer
    _program(tmp_path / "bin" / "curl",
             'case "$*" in *19450*) exit 0;; esac\n'
             'exec /usr/bin/env -i PATH=/usr/bin:/bin curl "$@"\n')
    env = {"HOME": str(tmp_path / "home"), "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}

    def run(*args):
        return subprocess.run(["sh", str(UI / "mpv" / "install.sh"), *args], env=env, text=True,
                              capture_output=True, timeout=60)

    helper = tmp_path / "home/.local/share/starfleet/mpv-helper.py"
    unit = tmp_path / "home/.config/systemd/user/mpv-helper.service"
    config = tmp_path / "home/.config/starfleet/mpv-helper.json"
    try:
        r = run(here + "/", "--media", "/mnt/films")
        assert r.returncode == 0, r.stderr
        assert "installed and running" in r.stdout
        assert helper.read_text() == (UI / "mpv" / "mpv-helper.py").read_text()
        assert str(helper) in unit.read_text()
        assert "restart mpv-helper.service" in (tmp_path / "systemctl").read_text()
        again = here.replace("127.0.0.1", "localhost")
        assert run(again).returncode == 0
        c = json.loads(config.read_text())
        assert (c["servers"], c["media"]) == ([here, again], "/mnt/films")  # both kept
        assert run("http://127.0.0.1:9").returncode == 1  # nobody there: the one installed stays
        assert helper.exists()
        assert run().returncode == 1
        assert run("--remove").returncode == 0
        assert not (helper.exists() or unit.exists() or config.exists())
    finally:
        web.shutdown()


def test_tab_skips_only_during_the_intro_and_outro(h, monkeypatch):
    monkeypatch.setattr(h, "skip_times", lambda episode, length: [
        {"kind": "INTRO", "start": 10.0, "end": 100.0},
        {"kind": "OUTRO", "start": 800.0, "end": 1000.0}])
    told = []
    s = h.Skips(lambda *c: told.append(c), {"showId": "s-1"})
    key = {"event": "client-message", "args": ["starfleet-skip"]}

    def at(t):
        told.clear()
        s.hear({"name": "time-pos", "data": t})
        return [c[0] for c in told]

    s.hear({"name": "duration", "data": None})
    s.hear({"name": "duration", "data": 1000.0})
    for _ in range(100):
        if s.times:
            break
        time.sleep(0.02)
    assert at(5.0) == [] and s.hear(key) == 0
    assert at(10.0) == ["enable-section", "show-text"]
    assert at(11.0) == []  # offered once
    assert s.hear(key) == 10.0 and told == [("seek", 100.0, "absolute+exact")]
    assert at(100.0) == ["disable-section", "show-text"]
    assert at(850.0)[0] == "enable-section"
    assert s.hear(key) == 100.0  # the outro skipped: seen to the end


@pytest.mark.parametrize("answer", [{"errors": [{}]}, {"data": None}, [], {"data": {
    "skipTimes": [{"kind": "INTRO"}]}}])
def test_an_older_server_or_an_odd_answer_offers_no_skip(h, monkeypatch, answer):
    monkeypatch.setattr(h, "graphql", lambda *a: answer)
    assert h.skip_times({"server": HERE, "token": "t", "showId": "s-1", "season": 1,
                         "episode": 1}, 1440.0) == []
