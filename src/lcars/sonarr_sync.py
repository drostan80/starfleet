"""LCARS → Sonarr, per season (PLAN-CODE phase 6) — RULEBOOK R5.5–R5.10.

A season status change drives Sonarr's monitoring for that TVDB season:
- planned / watching → the season's **future** episodes monitored (R2.12, R5.6),
  aired ones not; a season that was planned or watching already keeps its aired ones as
  they are ("Download season" may be fetching them, R2.12a);
- paused / dropped / skipped → that season **and every later one** unmonitored
  (R5.8); earlier seasons are untouched; after a skipped one, a later season you kept
  planned or are watching is untouched too (R2.16, 2026-12-30);
- completed → nothing (R5.7).
Only a TVDB season (and its parts) touches Sonarr (user 2026-12-18, the Apothecary
Diaries bug): a **mini**, special, mini group or individual season never does, so a skipped
mini cannot unmonitor its main season. A part acts on its TVDB season: planned / watching
monitors it; a stop applies only when **every** part of that season is stopped (a Part 2
skipped alone leaves the season monitored). Sonarr is only touched when the show is already there:
nothing is ever added to Sonarr from here (R5.9). Best effort: a failure opens a
review and never blocks the status change. Same for anime and TV (R5.10).
"""

from __future__ import annotations

from lcars import arr_tags, config, pending_review, service_health, sonarr_client, util

MONITOR = ("planned", "watching")
STOP = ("paused", "dropped", "skipped")


def _tvdb_season(conn, season_id: str) -> tuple[str | None, int | None]:
    """(show id, TVDB season number) of a TVDB season or one of its parts; (show, None) for
    anything else (mini, special, mini group, individual season: none touches Sonarr)."""
    row = conn.execute(
        "SELECT show_id, season_number, kind, parent_id FROM season WHERE id = ?", (season_id,)
    ).fetchone()
    if row is None or row[0] is None:
        return None, None
    if row[2] == "tvdb_season":
        return row[0], row[1]
    if row[2] == "part" and row[3] is not None:
        parent = conn.execute(
            "SELECT season_number FROM season WHERE id = ? AND kind = 'tvdb_season'", (row[3],)
        ).fetchone()
        return row[0], parent[0] if parent else None
    return row[0], None


def monitoring_actions(
    conn, statuses: dict[str, str | None]
) -> dict[str, list[tuple[int, str]]]:
    """{show id: [(TVDB season number, status)]} for `statuses` ({season id: its new status}).
    A TVDB season acts as is. A part monitors its season when planned / watching; it stops
    it only when every part of that season is stopped (the other parts' statuses come from
    `statuses`, else the database). Everything else is left out."""
    actions: dict[str, list[tuple[int, str]]] = {}
    for season_id, new in statuses.items():
        if new not in MONITOR and new not in STOP:
            continue
        show_id, number = _tvdb_season(conn, season_id)
        if not (show_id and number and number > 0):
            continue
        row = conn.execute("SELECT kind, parent_id FROM season WHERE id = ?",
                           (season_id,)).fetchone()
        if row[0] == "part" and new in STOP:
            siblings = conn.execute(
                "SELECT id, status FROM season WHERE parent_id = ? AND kind = 'part'",
                (row[1],)).fetchall()
            if any(statuses.get(sid, st) not in STOP for sid, st in siblings):
                continue
        actions.setdefault(show_id, []).append((number, new))
    return actions


def apply(conn, changes: list[tuple[str, str | None, str]]) -> None:
    """`changes`: (season id, old status, new status), as the status engine
    reports them. Sonarr's monitoring follows (below); the Maintainerr tags (`arr_tags`:
    ongoing / purge, from the show's status) follow every change, completed included."""
    _apply_monitoring(conn, changes)
    show_ids = {
        row[0]
        for season_id, _old, _new in changes
        if (row := conn.execute("SELECT show_id FROM season WHERE id = ?", (season_id,)).fetchone())
        and row[0]
    }
    arr_tags.sync_shows(conn, show_ids)


def _apply_monitoring(conn, changes: list[tuple[str, str | None, str]]) -> None:
    cfg = config.get_current()
    if not (cfg.sonarr_url and cfg.sonarr_api_key):
        return
    by_show = monitoring_actions(conn, {season_id: new for season_id, _old, new in changes})
    followed = {_tvdb_season(conn, season_id) for season_id, old, _new in changes if old in MONITOR}
    for show_id, actions in by_show.items():
        tvdb = conn.execute(
            "SELECT external_id FROM show_external_id WHERE show_id = ? AND service = 'tvdb'",
            (show_id,),
        ).fetchone()
        if tvdb is None:
            continue
        try:
            live = {r[0] for r in conn.execute(
                "SELECT season_number FROM season WHERE show_id = ? AND kind = 'tvdb_season'"
                " AND status IN ('planned', 'watching')", (show_id,))}
            _apply_show(cfg, int(tvdb[0]), actions, {n for s, n in followed if s == show_id}, live)
            service_health.record_success(conn, "sonarr")
        except sonarr_client.SonarrError as e:
            service_health.record_failure(conn, "sonarr", str(e))
            pending_review.open_or_extend(
                conn, "show", show_id, "sonarr_monitor", "sonarr", None, str(e)
            )


def _apply_show(cfg, tvdb_id: int, actions: list[tuple[int, str]], followed: set[int],
                live: set[int] = frozenset()) -> None:
    """`live`: the seasons planned or watching now; skipping an earlier one leaves them."""
    with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key) as client:
        series = client.series_by_tvdb_id(tvdb_id)
        if series is None:
            return  # not in Sonarr: never added from here (R5.9)
        monitor, stop_from, skipped = set(), None, set()
        for number, status in actions:
            if status in MONITOR:
                monitor.add(number)
            elif status == "skipped":
                skipped.add(number)
            else:
                stop_from = number if stop_from is None else min(stop_from, number)
        # A season set planned/watching in the same change wins over the
        # "and every later one" of a stop (R5.3: earlier seasons skipped,
        # the latest planned, in one go).
        kept = set()  # followed before, and monitored in Sonarr: its aired episodes stay as set
        for entry in series.get("seasons", []):
            n = entry.get("seasonNumber")
            if n in monitor:
                if n in followed and entry.get("monitored"):
                    kept.add(n)
                entry["monitored"] = True
            elif n is None:
                continue
            elif (stop_from is not None and n >= stop_from) or n in skipped or (
                    skipped and n >= min(skipped) and n not in live):
                entry["monitored"] = False
        if monitor:
            series["monitored"] = True
        client.update_series(series)
        if monitor:
            now = util.now_utc_iso()
            eps = [e for e in client.episodes(series["id"]) if e.get("seasonNumber") in monitor]
            future = [e["id"] for e in eps if not e.get("airDateUtc") or e["airDateUtc"] > now]
            aired = [e["id"] for e in eps if e.get("airDateUtc") and e["airDateUtc"] <= now
                     and e["seasonNumber"] not in kept]
            if future:
                client.monitor_episodes(future, True)
            if aired:
                client.monitor_episodes(aired, False)  # future episodes only (R2.12)


# ── is Sonarr in step? (sync_status.py: the Sync parts of the Reviews and show pages) ──


def wanted(conn, show_id: str) -> dict[int, bool]:
    """{TVDB season: whether its coming episodes should be monitored} from the statuses; a
    completed season says nothing (R5.7) and is left out."""
    statuses = dict(conn.execute(
        "SELECT id, status FROM season WHERE show_id = ? AND kind IN ('tvdb_season', 'part')"
        " AND status IS NOT NULL", (show_id,)).fetchall())
    out: dict[int, bool] = {}
    for number, status in monitoring_actions(conn, statuses).get(show_id, []):
        out[number] = out.get(number, False) or status in MONITOR
    return out


def _seasons(series: dict, episodes: list[dict]) -> dict[int, dict]:
    now = util.now_utc_iso()
    out = {s["seasonNumber"]: {"on": bool(s.get("monitored")), "episodes": 0, "files": 0,
                               "coming": 0, "coming_monitored": 0, "fetching": 0}
           for s in series.get("seasons", []) if s.get("seasonNumber") is not None}
    for e in episodes:
        s = out.get(e.get("seasonNumber"))
        if s is None:
            continue
        s["episodes"] += 1
        s["files"] += bool(e.get("hasFile"))
        if not e.get("airDateUtc") or e["airDateUtc"] > now:
            s["coming"] += 1
            s["coming_monitored"] += bool(e.get("monitored"))
        s["fetching"] += bool(e.get("monitored") and not e.get("hasFile"))
    return out


def out_of_step(season: dict, want: bool | None, series_on: bool) -> bool:
    """Sonarr would miss a coming episode of a season you follow, or still fetch one of a season
    you stopped. Aired episodes of a followed season are as you left them (R2.12a)."""
    if want is None:
        return False
    if want:
        return bool(season["coming"]) and not (
            series_on and season["on"] and season["coming_monitored"] == season["coming"])
    return series_on and season["fetching"] > 0


def look(cfg, tvdb_id: int) -> dict | None:
    """{slug, monitored, seasons: {number: counts}}, or None when Sonarr lacks the show."""
    with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key) as client:
        series = client.series_by_tvdb_id(tvdb_id)
        if series is None:
            return None
        return {"slug": series.get("titleSlug"), "monitored": bool(series.get("monitored")),
                "seasons": _seasons(series, client.episodes(series["id"]))}


def resync(cfg, tvdb_id: int, want: dict[int, bool]) -> list[int]:
    """Sets the monitoring of the seasons that are out of step, and only theirs: a stopped season
    does not take the later ones with it here, each has its own status. Nothing is searched.
    Returns their numbers."""
    with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key) as client:
        series = client.series_by_tvdb_id(tvdb_id)
        if series is None:
            raise sonarr_client.SonarrError("this show is not in Sonarr")
        episodes = client.episodes(series["id"])
        now, on = util.now_utc_iso(), bool(series.get("monitored"))
        wrong = {n for n, s in _seasons(series, episodes).items()
                 if out_of_step(s, want.get(n), on)}
        if not wrong:
            return []
        for entry in series.get("seasons", []):
            if entry.get("seasonNumber") in wrong:
                entry["monitored"] = want[entry["seasonNumber"]]
        if any(want[n] for n in wrong):
            series["monitored"] = True
        client.update_series(series)
        # Sonarr applies a season's switch to all its episodes: each is set as it should be
        start, stop = [], []
        for e in episodes:
            if e.get("seasonNumber") not in wrong:
                continue
            coming = not e.get("airDateUtc") or e["airDateUtc"] > now
            follow = want[e["seasonNumber"]] and (coming or bool(e.get("monitored")))
            (start if follow else stop).append(e["id"])
        if start:
            client.monitor_episodes(start, True)
        if stop:
            client.monitor_episodes(stop, False)
        return sorted(wrong)
