"""Status engine — every season/show status rule in one place (PLAN-CODE phase 4).

RULEBOOK §2.2/§2.4. A *level* is a season row: a TVDB season, a part (an
AniList/MAL cour under it), a special run, or an individual season. Its
episodes are those whose absolute number falls in its spans (P1); a level
without spans yet falls back to its TVDB season's episodes.

- R2.13  show status = its last non-skipped TVDB season's status; every
         season skipped → skipped; a season watching with only planned ones
         after it → watching (2026-12-30).
- R2.13a a status picked on the show applies to that last season; watching to
         the season you are at (`_season_to_watch`, 2026-12-30), and completed,
         paused and dropped too while one is in progress.
- R2.14  planned + an episode watched → watching (the only automatic path);
         that watch taken back → as it was before (`after_unwatch`).
- R2.15  every episode of a level watched → completed, also when paused or
         dropped; a level set completed → all its episodes watched (R2.7),
         unaired included, after a warning (R3.4).
- R2.16  a new season: after completed/watching/planned → planned; after
         paused/dropped/skipped → skipped. Setting a season paused/dropped/
         skipped re-skips later seasons auto-added as planned, and those you
         set planned after a warning (Q-J4); for skipped it always asks, and
         you may keep them (2026-12-30).
- R2.18  a TVDB season's status cascades to its parts (a completed part stays
         completed); the season's status follows its parts.
- R2.19  earlier seasons found late → skipped.

Functions write `season.status` through `season_status_log` and return an
`Effects` record; the caller pushes (AniList/MAL/Sonarr stay in resolvers).
A rule needing your confirmation raises `NeedsConfirmation` (phase 4.3).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from lcars import ids, season_status_log, util

AUTO = "status_rules"
STOP_FOLLOWING = ("paused", "dropped", "skipped")


class NeedsConfirmation(Exception):
    """A change the user must confirm first (R3.4, R2.16/Q-J4)."""


@dataclass
class Effects:
    seasons: list[tuple[str, str | None, str]] = field(default_factory=list)  # id, old, new
    show: tuple[str, str] | None = None  # old, new
    watched: list[tuple[int, int]] = field(default_factory=list)  # (season, episode)

    def merge(self, other: Effects) -> Effects:
        self.seasons += other.seasons
        self.show = other.show or self.show
        self.watched += other.watched
        return self


def _season(conn, season_id: str):
    return conn.execute("SELECT * FROM season WHERE id = ?", (season_id,)).fetchone()


def _set(conn, season, status: str, changed_by: str, manual: bool, fx: Effects) -> None:
    old = season["status"]
    if season_status_log.set_status(conn, season["id"], status, changed_by):
        fx.seasons.append((season["id"], old, status))
    conn.execute(
        "UPDATE season SET status_set_manually = ? WHERE id = ?", (1 if manual else 0, season["id"])
    )


def _parts(conn, season_id: str) -> list:
    return conn.execute(
        "SELECT * FROM season WHERE parent_id = ? AND kind = 'part' ORDER BY part_number",
        (season_id,)
    ).fetchall()


def _stop(conn, season, status: str, changed_by: str, manual: bool, fx: Effects) -> None:
    """A season stopped with its show or an earlier season, and its parts with it (R2.18): parts
    left planned gave the season its planned back at once (Bungo Stray Dogs, 2026-12-28)."""
    _set(conn, season, status, changed_by, manual, fx)
    for part in _parts(conn, season["id"]):
        if part["status"] != "completed":
            _set(conn, part, status, changed_by, manual, fx)


def level_episodes(conn, season) -> list:
    """The episodes of one level (P1: by its spans)."""
    if season["show_id"] is None:
        return []
    spans = conn.execute(
        "SELECT abs_from, abs_to FROM season_span WHERE season_id = ?", (season["id"],)
    ).fetchall()
    cols = "id, season, episode, state, air_date_utc, air_aired_at"
    if spans:
        where = " OR ".join("absolute_number BETWEEN ? AND ?" for _ in spans)
        return conn.execute(
            f"SELECT {cols} FROM episode WHERE show_id = ? AND ({where})",
            (season["show_id"], *[v for s in spans for v in (s[0], s[1])]),
        ).fetchall()
    if season["kind"] == "tvdb_season" and season["season_number"]:
        return conn.execute(
            f"SELECT {cols} FROM episode WHERE show_id = ? AND season = ?",
            (season["show_id"], season["season_number"]),
        ).fetchall()
    return []


def _tvdb_seasons(conn, show_id: str) -> list:
    return conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'tvdb_season' AND season_number > 0"
        " ORDER BY season_number",
        (show_id,),
    ).fetchall()


def last_season(conn, show_id: str):
    """The last TVDB season that isn't skipped (R2.13)."""
    for season in reversed(_tvdb_seasons(conn, show_id)):
        if season["status"] != "skipped":
            return season
    return None


# ── R2.10: skipped = not followed ──────────────────────────────────────


def _held_sql(alias: str, status: str, kind: str = "<> 'tvdb_season'") -> str:
    return (
        "SELECT 1 FROM season z JOIN season_span zs ON zs.season_id = z.id"
        f" WHERE z.show_id = {alias}.show_id AND z.kind {kind}"
        f" AND COALESCE(z.status, 'planned') {status}"
        f" AND {alias}.absolute_number BETWEEN zs.abs_from AND zs.abs_to"
    )


def followed_sql(alias: str = "episode") -> str:
    """SQL condition: the episode isn't in a skipped level (R2.10) — for lists
    (calendar, next-up, backlog), availability and air-date updates. A level is
    its TVDB season, or a part, mini or special holding the episode.
    A season-0 episode no level holds is not followed once the show is dropped or
    skipped (R2.13c)."""
    return (
        f"(NOT EXISTS (SELECT 1 FROM season z WHERE z.show_id = {alias}.show_id"
        f" AND z.kind = 'tvdb_season' AND z.season_number = {alias}.season"
        " AND z.status = 'skipped')"
        f" AND NOT EXISTS (SELECT 1 FROM season z WHERE z.id = {alias}.season_id"
        " AND z.status = 'skipped')"
        # a part, mini or special holds its episodes by its spans; one that a followed level
        # holds too stays followed (a film inside a skipped group). A part's span also runs
        # over the minis aired during it: following the part does not follow them
        f" AND NOT (EXISTS ({_held_sql(alias, "= 'skipped'", "= 'special'")})"
        f" AND NOT EXISTS ({_held_sql(alias, "<> 'skipped'", "= 'special'")}))"
        f" AND NOT (EXISTS ({_held_sql(alias, "= 'skipped'", "= 'part'")})"
        f" AND NOT EXISTS ({_held_sql(alias, "<> 'skipped'")}))"
        f" AND NOT ({alias}.season = 0 AND {alias}.season_id IS NULL"
        f" AND EXISTS (SELECT 1 FROM show sh WHERE sh.id = {alias}.show_id"
        " AND sh.status IN ('dropped', 'skipped'))))"
    )


def episode_followed(conn, episode_id: str) -> bool:
    return conn.execute(
        f"SELECT 1 FROM episode WHERE id = ? AND {followed_sql()}", (episode_id,)
    ).fetchone() is not None


# ── R2.16 / R2.19: a season LCARS creates on its own ────────────────────


def new_season_status(conn, show_id: str, season_number: int) -> str:
    seasons = _tvdb_seasons(conn, show_id)
    if any(s["season_number"] > season_number for s in seasons):
        return "skipped"  # R2.19: found after a later one is tracked
    previous = [s for s in seasons if s["season_number"] < season_number]
    if previous and previous[-1]["status"] in STOP_FOLLOWING:
        return "skipped"
    return "planned"


# ── R2.13: show status ─────────────────────────────────────────────────


WATCHED_STATUSES = ("watching", "completed", "paused", "dropped")


def _at(seasons) -> object | None:
    """The last season you have a status on (not planned, not skipped): where you are."""
    touched = [s for s in seasons if s["status"] in WATCHED_STATUSES]
    return touched[-1] if touched else None


def _season_to_watch(seasons):
    """Where "watching" picked on the show goes (R2.13a, 2026-12-30): the season in progress
    (watching or paused), else the next planned one, else the last not skipped; None when
    that leaves only a finished or dropped season with skipped ones after it (R2.13b (2))."""
    live = [s for s in seasons if s["status"] != "skipped"]
    at = _at(live)
    if at is not None and at["status"] in ("watching", "paused"):
        return at
    for s in live:
        if s["status"] in ("planned", None) and (
                at is None or s["season_number"] > at["season_number"]):
            return s
    return live[-1] if live and live[-1]["id"] == seasons[-1]["id"] else None


def _part_to_watch(parts):
    """The part "watching" picked on its season goes to (R2.18, 2026-12-30): the one in progress,
    else the first not finished; a skipped one only when nothing else is left."""
    for wanted in (("watching",), ("paused",), ("planned", None, "dropped"), ("skipped",)):
        for part in parts:
            if part["status"] in wanted:
                return part
    return None


def derive_show_status(conn, show_id: str) -> str | None:
    seasons = _tvdb_seasons(conn, show_id)
    if not seasons:
        return None
    last = last_season(conn, show_id)
    if last is not None and last["status"] == "planned":
        at = _at(seasons)
        if at is not None and at["status"] == "watching":
            last = at  # R2.13 (2026-12-30): only planned seasons after the one you watch
    picked = conn.execute(
        "SELECT skip_picked FROM show WHERE id = ?", (show_id,)
    ).fetchone()
    if picked is not None and picked["skip_picked"]:
        # R2.13b: skipped picked on the show — skipped if no season was ever
        # watched; else its last non-skipped season, completed reading dropped.
        if last is None or not any(s["status"] in WATCHED_STATUSES for s in seasons):
            return "skipped"
        return "dropped" if last["status"] == "completed" else last["status"]
    if last is None:
        return "skipped"
    return last["status"]  # a season without a status (§2.2 gap) changes nothing


def _clear_skip_picked(conn, show_id: str | None) -> None:
    """R2.13b (c): your next status pick (not skipped) ends the exception."""
    if show_id:
        conn.execute("UPDATE show SET skip_picked = 0 WHERE id = ?", (show_id,))


def recompute_show(conn, show_id: str, changed_by: str) -> Effects:
    """Write the derived show status (R2.13, R2.17). Untracked shows (the skip
    list) keep theirs."""
    fx = Effects()
    show = conn.execute("SELECT status, tracked FROM show WHERE id = ?", (show_id,)).fetchone()
    if show is None or not show["tracked"]:
        return fx
    new = derive_show_status(conn, show_id)
    if new is None or new == show["status"]:
        return fx
    now = util.now_utc_iso()
    conn.execute("UPDATE show SET status = ?, updated_at = ? WHERE id = ?", (new, now, show_id))
    conn.execute(
        "INSERT INTO status_change"
        " (id, show_id, previous_status, new_status, changed_at, changed_by)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (ids.generate_id(conn, "c"), show_id, show["status"], new, now, changed_by),
    )
    fx.show = (show["status"], new)
    return fx


# ── R2.14 / R2.15 / R2.18: after episodes change ───────────────────────


def _parent_from_parts(conn, parent, changed_by: str, fx: Effects) -> None:
    parts = conn.execute(
        "SELECT status FROM season WHERE parent_id = ? AND kind = 'part'", (parent["id"],)
    ).fetchall()
    statuses = {p["status"] or "planned" for p in parts}
    if not statuses:
        return
    if len(statuses) == 1:
        new = statuses.pop()
    elif "watching" in statuses or ("completed" in statuses and statuses & {"planned"}):
        new = "watching"  # R2.18: part 1 completed + part 2 planned → watching
    else:
        return  # a mix the rulebook doesn't decide: left as it is
    _set(conn, parent, new, changed_by, False, fx)


def skip_new_level(conn, season_id: str) -> Effects:
    """A season recorded because it follows something you stopped: skipped (R2.16), by LCARS."""
    fx = Effects()
    _set(conn, _season(conn, season_id), "skipped", AUTO, False, fx)
    fx.merge(recompute_show(conn, _season(conn, season_id)["show_id"], AUTO))
    return fx


def follow_part_again(conn, part_id: str, changed_by: str) -> Effects:
    """You add a part you want to a season you skipped or dropped (R3.4): the season is followed
    again, or the part would be on no list. Its other parts keep their own status."""
    fx = Effects()
    part = _season(conn, part_id)
    if part is None or part["kind"] != "part" or part["status"] in STOP_FOLLOWING:
        return fx
    parent = _season(conn, part["parent_id"])
    if parent["status"] in STOP_FOLLOWING:
        _set(conn, parent, part["status"], changed_by, True, fx)
        _clear_skip_picked(conn, part["show_id"])
        fx.merge(recompute_show(conn, part["show_id"], changed_by))
    return fx


def episode_count_confirmed(conn, level, count: int) -> bool:
    """R2.15a: is the level's episode count known to be complete? An AniList (or MAL)
    total that equals the episodes LCARS holds (its release status is beside the point);
    with an entry that gives no total yet, no; a level with no list entry: its series has
    ended (Sonarr) or a later season exists."""
    if level["episode_total"] is not None:
        return level["episode_total"] == count
    if level["anilist_id"] is not None or level["mal_id"] is not None:
        return False  # an entry that hasn't said how long it is (airing, announced)
    show = conn.execute("SELECT series_status FROM show WHERE id = ?",
                        (level["show_id"],)).fetchone()
    if show is not None and (show["series_status"] or "").lower() == "ended":
        return True
    number = level["season_number"]
    if number is None:
        return False
    return conn.execute(
        "SELECT 1 FROM season z WHERE z.show_id = ? AND z.kind = 'tvdb_season'"
        " AND z.season_number > ? AND EXISTS (SELECT 1 FROM episode e WHERE"
        " e.show_id = z.show_id AND e.season = z.season_number) LIMIT 1",
        (level["show_id"], number)).fetchone() is not None


def after_episodes_changed(
    conn, show_id: str, changed_by: str = AUTO, require_confirmed: bool = True
) -> Effects:
    """R2.14, R2.15 on every level of the show, then R2.18 and R2.13. R2.15a: a level
    completes by itself only with a confirmed episode count (`require_confirmed`; the
    rebuild's derivation of historical data turns it off — past seasons aren't reviewed)."""
    fx = Effects()
    levels = conn.execute(
        "SELECT * FROM season WHERE show_id = ? ORDER BY kind = 'tvdb_season'", (show_id,)
    ).fetchall()  # parts and specials first, TVDB seasons after (R2.18)
    for level in levels:
        if level["status"] == "skipped":
            continue
        eps = level_episodes(conn, level)
        if not eps:
            continue
        watched = [e for e in eps if e["state"] == "watched"]
        if len(watched) == len(eps) and (
            not require_confirmed or episode_count_confirmed(conn, level, len(eps))
        ):
            if level["status"] != "completed":
                _set(conn, level, "completed", changed_by, False, fx)
        elif watched and (level["status"] or "planned") == "planned":
            _set(conn, level, "watching", changed_by, False, fx)
    for parent in conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'tvdb_season'"
        " AND id IN (SELECT parent_id FROM season WHERE kind = 'part')",
        (show_id,),
    ).fetchall():
        _parent_from_parts(conn, _season(conn, parent["id"]), changed_by, fx)
    return fx.merge(recompute_show(conn, show_id, changed_by))


def after_unwatch(conn, show_id: str, season: int, episode: int, watched_at: str,
                  changed_by: str) -> Effects:
    """R2.14 (2026-12-30): a watch taken back. A level LCARS itself moved to watching and that has
    no watched episode left goes back to the status it had (planned, or skipped); one you set
    watching stays. Called once the episode is unwatched. `watched_at`: of the deleted watch."""
    fx = Effects()
    ended_skip = None
    for level in conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND status = 'watching' AND status_set_manually = 0"
        " ORDER BY kind = 'tvdb_season'", (show_id,)
    ).fetchall():
        eps = level_episodes(conn, level)
        if not any((e["season"], e["episode"]) == (season, episode) for e in eps) or any(
                e["state"] == "watched" for e in eps):
            continue
        before = conn.execute(
            "SELECT previous_status, new_status, changed_at FROM season_status_change"
            " WHERE season_id = ? ORDER BY changed_at DESC, rowid DESC LIMIT 1", (level["id"],)
        ).fetchone()
        if before is None or before["new_status"] != "watching" or (
                before["previous_status"] not in ("planned", "skipped")):
            continue
        _set(conn, level, before["previous_status"], changed_by, False, fx)
        conn.execute("UPDATE season SET started_at = NULL WHERE id = ? AND started_at = ?",
                     (level["id"], watched_at))
        if before["previous_status"] == "skipped":
            ended_skip = before["changed_at"]
    if not fx.seasons:
        return fx
    if ended_skip is not None:
        # that watch had ended the show-level exception (R2.13b (c)): it holds again
        show = conn.execute(
            "SELECT previous_status, new_status, changed_at FROM status_change WHERE show_id = ?"
            " ORDER BY changed_at DESC, rowid DESC LIMIT 1", (show_id,)).fetchone()
        if (show is not None and show["new_status"] == "watching"
                and show["previous_status"] == "dropped" and show["changed_at"] >= ended_skip
                and derive_show_status(conn, show_id) == "completed"):
            conn.execute("UPDATE show SET skip_picked = 1 WHERE id = ?", (show_id,))
    return fx.merge(recompute_show(conn, show_id, changed_by))


# ── Setting a status ───────────────────────────────────────────────────


def _mark_watched(conn, show_id: str, eps, fx: Effects) -> None:
    now = util.now_utc_iso()
    for e in eps:
        if e["state"] == "watched":
            continue
        conn.execute(
            "INSERT INTO watch_event (id, show_id, season, episode, watched_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (ids.generate_id(conn, "w"), show_id, e["season"], e["episode"], now, now),
        )
        conn.execute(
            "UPDATE episode SET state = 'watched', updated_at = ? WHERE id = ?", (now, e["id"])
        )
        fx.watched.append((e["season"], e["episode"]))


def set_level_status(
    conn, season_id: str, status: str | None, changed_by: str, *,
    confirmed: bool = False, manual: bool = True, skip_later: bool | None = None,
) -> Effects:
    """A status set on one level (you, or AniList/MAL on your behalf). `skip_later`: your
    answer when a season is skipped and planned ones follow it (R2.16); without it,
    `confirmed` skips them."""
    season = _season(conn, season_id)
    fx = Effects()
    if season is None:
        return fx
    show_id = season["show_id"]
    now = util.now_utc_iso()

    if status == "completed":
        eps = level_episodes(conn, season)
        unaired = [e for e in eps if e["state"] != "watched"
                   and (e["air_date_utc"] is None
                        or (e["air_aired_at"] or e["air_date_utc"]) > now)]
        if unaired and not confirmed:
            raise NeedsConfirmation(
                f"setting this season completed will mark {len(unaired)} unaired episode(s)"
                " watched — pass confirmed: true to proceed"
            )
    later = []
    if status in STOP_FOLLOWING and season["kind"] == "tvdb_season" and show_id:
        later = [s for s in _tvdb_seasons(conn, show_id)
                 if s["season_number"] > season["season_number"] and s["status"] == "planned"]
        later_planned_by_you = [s for s in later if s["status_set_manually"]]
        if status == "skipped" and later and skip_later is None and not confirmed:
            names = ", ".join(f"S{s['season_number']}" for s in later)
            raise NeedsConfirmation(
                f"{names} after it: planned. Skip the later seasons too?"
                " — pass confirmed: true to proceed"
            )
        if status != "skipped" and later_planned_by_you and not confirmed:
            raise NeedsConfirmation(
                f"this show has {len(later_planned_by_you)} later season(s) you set planned"
                " — skip all of them? pass confirmed: true to proceed"
            )

    _set(conn, season, status, changed_by, manual, fx)
    if manual and status != "skipped":
        _clear_skip_picked(conn, show_id)
    if status == "completed":
        _mark_watched(conn, show_id, level_episodes(conn, season), fx)  # R2.7
    # R2.18: cascade to parts, a completed part stays completed; watching goes to one part.
    parts = _parts(conn, season_id)
    at = _part_to_watch(parts) if status == "watching" else None
    for part in parts:
        if part["status"] == "completed" and status != "completed":
            continue
        if at is not None and part["id"] != at["id"]:
            if season["status"] in STOP_FOLLOWING and part["status"] in STOP_FOLLOWING:
                _set(conn, part, "planned", changed_by, False, fx)  # the season is followed again
            continue
        _set(conn, part, status, changed_by, manual, fx)
        if status == "completed":
            _mark_watched(conn, show_id, level_episodes(conn, part), fx)
    # R2.16: later seasons stop being followed.
    if status == "skipped" and skip_later is False:
        for s in later:  # your say: they stay planned
            conn.execute("UPDATE season SET status_set_manually = 1 WHERE id = ?", (s["id"],))
    else:
        for s in later:
            _stop(conn, s, "skipped", AUTO, False, fx)
    if show_id:
        fx.merge(after_episodes_changed(conn, show_id, changed_by))
    return fx


def watched_in_skipped_season(conn, show_id: str, season_number: int | None,
                              changed_by: str) -> Effects:
    """R2.13b: watching an episode of a skipped season makes it watching
    (R2.14 extended); earlier and later skipped seasons stay skipped (d); the
    show-level exception ends (c). Called by the watch mutations, before
    `after_episodes_changed`."""
    fx = Effects()
    if season_number is None:
        return fx
    season = conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND season_number = ? AND kind = 'tvdb_season'",
        (show_id, season_number),
    ).fetchone()
    if season is not None and season["status"] == "skipped":
        _set(conn, season, "watching", changed_by, False, fx)
        for part in _parts(conn, season["id"]):  # or it is skipped again
            if part["status"] == "skipped" and any(
                    e["state"] == "watched" for e in level_episodes(conn, part)):
                _set(conn, part, "watching", changed_by, False, fx)
        _clear_skip_picked(conn, show_id)
    return fx


def _last_watched_is_completed(seasons) -> bool:
    """R2.13c: the last season you have a status on (not planned / skipped) is completed."""
    touched = [s for s in seasons if s["status"] in WATCHED_STATUSES]
    return bool(touched) and touched[-1]["status"] == "completed"


def set_show_status(
    conn, show_id: str, status: str, changed_by: str, *, confirmed: bool = False
) -> Effects:
    """A status picked on the show (`_pick_on_show`). Dropped or skipped also skips every season
    you have not started, earlier ones too, and the specials LCARS planned, and drops what is
    still being watched: nothing of a show you stopped stays open (R2.13d, 2026-12-30;
    Twisted-Wonderland kept its S1)."""
    fx = _pick_on_show(conn, show_id, status, changed_by, confirmed=confirmed)
    if status not in ("dropped", "skipped"):
        return fx
    for season in _tvdb_seasons(conn, show_id):
        if season["status"] in ("planned", None):
            _stop(conn, season, "skipped", AUTO, False, fx)
        elif season["status"] == "watching":
            _stop(conn, season, "dropped", AUTO, False, fx)
    _skip_planned_specials(conn, show_id, fx)
    for special in conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'special' AND status = 'watching'"
        " AND status_set_manually = 0", (show_id,)
    ).fetchall():
        _set(conn, special, "dropped", AUTO, False, fx)
    return fx.merge(recompute_show(conn, show_id, changed_by))


def _pick_on_show(
    conn, show_id: str, status: str, changed_by: str, *, confirmed: bool = False
) -> Effects:
    """R2.13a: a status picked on the show applies to its last non-skipped
    season; the show is then derived. R2.13b for skipped, and for any pick on a
    show with skipped seasons. A show with no season takes it as is."""
    seasons = _tvdb_seasons(conn, show_id)
    has_skipped = any(s["status"] == "skipped" for s in seasons)
    if status == "skipped" and seasons:
        return _skip_show(conn, show_id, changed_by, confirmed=confirmed)
    if has_skipped and not confirmed:
        raise NeedsConfirmation(
            "this show has skipped seasons — pass confirmed: true to proceed"
        )  # R2.13b (1)
    if status == "dropped" and _last_watched_is_completed(seasons):
        # R2.13c: dropping after a completed season leaves it completed; later seasons
        # (untouched, planned) are skipped and the show reads dropped (the R2.13b exception).
        return _skip_show(conn, show_id, changed_by, confirmed=confirmed)
    if status == "watching" and seasons:
        target = _season_to_watch(seasons)  # R2.13a: the season you are at, not the last
        if target is not None:
            _clear_skip_picked(conn, show_id)
            return set_level_status(conn, target["id"], status, changed_by, confirmed=confirmed)
    if status in ("completed", "paused", "dropped") and seasons:
        at = _at(seasons)
        if at is not None and at["status"] in ("watching", "paused"):
            # R2.13a (2026-12-30): the season in progress, only planned or skipped ones follow it
            _clear_skip_picked(conn, show_id)
            return set_level_status(conn, at["id"], status, changed_by, confirmed=confirmed)
    if has_skipped and status in ("completed", "watching", "planned"):
        # R2.13b (2)/(b): these go on the show's last season, skipped or not.
        _clear_skip_picked(conn, show_id)
        return set_level_status(conn, seasons[-1]["id"], status, changed_by, confirmed=True)
    _clear_skip_picked(conn, show_id)
    last = last_season(conn, show_id)
    if last is not None:
        return set_level_status(conn, last["id"], status, changed_by, confirmed=confirmed)
    fx = Effects()
    if not seasons:
        show = conn.execute("SELECT status FROM show WHERE id = ?", (show_id,)).fetchone()
        if show is not None and show["status"] != status:
            now = util.now_utc_iso()
            conn.execute(
                "UPDATE show SET status = ?, updated_at = ? WHERE id = ?", (status, now, show_id)
            )
            conn.execute(
                "INSERT INTO status_change"
                " (id, show_id, previous_status, new_status, changed_at, changed_by)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ids.generate_id(conn, "c"), show_id, show["status"], status, now, changed_by),
            )
            fx.show = (show["status"], status)
        return fx
    # Every season skipped: the picked status goes on the last one (R2.13a).
    return set_level_status(conn, seasons[-1]["id"], status, changed_by, confirmed=confirmed)


def question(conn, status: str, *, show_id: str | None = None, season_id: str | None = None):
    """What LCARS would ask you before this change, or None. The change is tried and rolled
    back, so the answer always follows the rules above; nothing is stored or sent."""
    conn.execute("SAVEPOINT question")
    try:
        if season_id:
            set_level_status(conn, season_id, status, "question")
        else:
            set_show_status(conn, show_id, status, "question")
        return None
    except NeedsConfirmation as e:
        return str(e)
    finally:
        conn.execute("ROLLBACK TO question")
        conn.execute("RELEASE question")


def _skip_planned_specials(conn, show_id: str, fx: Effects) -> None:
    """Planned specials the engine added, not ones you set (R2.13c)."""
    for special in conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'special' AND status_set_manually = 0"
        " AND COALESCE(status, 'planned') = 'planned'", (show_id,)
    ).fetchall():
        _set(conn, special, "skipped", AUTO, False, fx)


def _skip_show(conn, show_id: str, changed_by: str, *, confirmed: bool) -> Effects:
    """R2.13b: the last non-skipped season is skipped — or, when a season is in
    progress (watching), that one is dropped after a warning (a) — later
    seasons are skipped; the show reads dropped (skipped if nothing was ever
    watched)."""
    fx = Effects()
    in_progress = [s for s in _tvdb_seasons(conn, show_id) if s["status"] == "watching"]
    if in_progress and not confirmed:
        raise NeedsConfirmation(
            f"season {in_progress[-1]['season_number']} is in progress; proceeding switches it"
            " to dropped — pass confirmed: true to proceed"
        )
    seasons = _tvdb_seasons(conn, show_id)
    if in_progress:
        target = in_progress[-1]
        _stop(conn, target, "dropped", changed_by, True, fx)
        after = target["season_number"]
    else:
        # Every planned season after the last one you watched is skipped;
        # the watched ones don't change (R2.13b).
        watched = [s for s in seasons if s["status"] in WATCHED_STATUSES]
        after = watched[-1]["season_number"] if watched else 0
    for later in seasons:
        if later["season_number"] > after and later["status"] in ("planned", None):
            _stop(conn, later, "skipped", changed_by if not in_progress else AUTO,
                  not in_progress, fx)
    _skip_planned_specials(conn, show_id, fx)  # they stop being followed too (R2.13c)
    conn.execute("UPDATE show SET skip_picked = 1 WHERE id = ?", (show_id,))
    return fx.merge(after_episodes_changed(conn, show_id, changed_by))
