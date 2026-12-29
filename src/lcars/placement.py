"""Where a new AniList/MAL entry goes when it continues a show LCARS already knows (R1.10a, R3.1).

The add check (`add_check`) places what Fribb or TVDB confirm. A brand-new season is in neither yet,
so it used to end up "waiting for TVDB" (or refused as "already tracked") although AniList itself
says what it follows. This module answers two questions, reading only:

  1. which show: AniList's PREQUEL link → a TVDB id → the same title in any language or alias, once
     endings like "2nd Season", "Part 2", "第2期" are taken off (exact match, never "looks like");
  2. which season, by the episodes in absolute order (never by the number in the title): the season
     whose episodes are its own by date or count → another part of the season it follows → the next
     season after the last real one, filling the empty level when there is one.

A one-episode special that sits on a TVDB season number without episodes is not a real season: the
entry takes that number and the special goes to its own place (13.5 …).

The answer is a PROPOSAL: nothing is attached until the user says yes (`apply`), so a title alone
never links anything by itself (R3.7).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import time
import unicodedata

from lcars import (
    add_check,
    air_sources,
    anilist_client,
    fribb,
    level_reconcile,
    status_rules,
    util,
)

log = logging.getLogger(__name__)

_TTL = 6 * 3600
_cache: dict[int, tuple[float, dict | None]] = {}
_PIECES = ("MOVIE", "SPECIAL", "OVA")
_MIN_FREE = 4  # fewer unclaimed episodes than this is a recap or a TVDB extra, not a cour


class Refused(Exception):
    """Nothing is changed; the message says why."""


# ── titles ──────────────────────────────────────────────────────────────

_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "vi": 6, "vii": 7, "viii": 8}
_NUM = r"(\d+|ii|iii|iv|vi|vii|viii)"
_PART = re.compile(rf"(?:\b(?:part|cour)\s*{_NUM}|\b(\d+)(?:st|nd|rd|th)\s+cour"
                   r"|第\s*(\d+)\s*クール)[\s)\]]*$")
_SEASON = re.compile(rf"(?:\bseason\s*{_NUM}|\b(\d+)(?:st|nd|rd|th)\s+season|\bs(\d+)"
                     r"|第?\s*(\d+)\s*期|(?<=\s)(ii|iii|iv|vi|vii|viii)"
                     rf"|\b({'|'.join(_WORDS)})\s+season)[\s)\]]*$")
_FINAL = re.compile(r"\b(?:the\s+)?final\s+season[\s)\]]*$")


def _norm(title: str) -> str:
    return unicodedata.normalize("NFKC", title or "").casefold().strip()


def _number(match) -> int:
    value = next(g for g in match.groups() if g)
    return _WORDS.get(value) or _ROMAN.get(value) or int(value)


def split_title(title: str) -> tuple[str, int | None, int | None]:
    """(what the show is called, the season number in the title, the part number in it)."""
    t, season, part = _norm(title), None, None
    while True:
        for rx in (_PART, _SEASON, _FINAL):
            m = rx.search(t)
            if m and m.start() > 0:
                if rx is _PART and part is None:
                    part = _number(m)
                elif rx is _SEASON and season is None:
                    season = _number(m)
                t = t[:m.start()].rstrip(" :-–—・,([")
                break
        else:
            break
    return "".join(ch for ch in t if ch.isalnum()), season, part


def full_key(title: str) -> str:
    """The whole title, letters and digits of any script only."""
    return "".join(ch for ch in _norm(title) if ch.isalnum())


def title_index(conn) -> dict[str, set[str]]:
    """{title without its season ending: show ids} over every title and alias of the shows LCARS
    follows and the ones you skipped."""
    index: dict[str, set[str]] = {}
    rows = conn.execute(
        "SELECT id, display_title_override, title_english, title_romaji, title_native FROM show"
        " WHERE media_shape = 'episodic' AND (tracked = 1 OR status = 'skipped')"
    ).fetchall()
    names = [(r["id"], t) for r in rows for t in tuple(r)[1:] if t]
    known = {r["id"] for r in rows}
    names += [(sid, t) for sid, t in conn.execute("SELECT show_id, synonym FROM show_synonym")
              if sid in known]
    for show_id, title in names:
        key = split_title(title)[0]
        if len(key) >= 3 or (len(key) == 2 and not key.isascii()):
            index.setdefault(key, set()).add(show_id)
    return index


# ── AniList ─────────────────────────────────────────────────────────────


def flatten(media: dict) -> dict:
    d = media.get("startDate") or {}
    t = media.get("title") or {}
    return {
        "start": level_reconcile._start(media), "start_year": d.get("year"),
        "episodes": media.get("episodes"), "status": media.get("status"),
        "format": media.get("format"), "mal_id": media.get("idMal"),
        "title": t.get("english") or t.get("romaji") or t.get("native"),
        "titles": [x for x in (t.get("english"), t.get("romaji"), t.get("native"),
                               *(media.get("synonyms") or [])) if x],
        "prequels": prequel_ids(media),
    }


def prequel_ids(media: dict) -> list[int]:
    return [e["node"]["id"] for e in (media.get("relations") or {}).get("edges") or []
            if e.get("relationType") == "PREQUEL" and (e.get("node") or {}).get("type") == "ANIME"]


def links_for(anilist_ids) -> dict[int, dict | None]:
    """What AniList says about each entry (dates, count, format, titles, what it follows), in
    batches of 50 and remembered six hours. Raises AniListError when it can't be reached."""
    now = time.time()
    wanted = [int(i) for i in dict.fromkeys(anilist_ids) if i is not None]
    need = [i for i in wanted if i not in _cache or now - _cache[i][0] > _TTL]
    for k in range(0, len(need), 50):
        batch = need[k:k + 50]
        got = {m["id"]: m for m in anilist_client.fetch_media_links(batch)}
        for i in batch:
            _cache[i] = (now, flatten(got[i]) if i in got else None)
    return {i: _cache[i][1] for i in wanted}


def remember(media_list: list[dict]) -> None:
    """What a Discover page fetched is not asked for again when one of its cards is added."""
    now = time.time()
    for m in media_list:
        if "relations" in m:
            _cache[int(m["id"])] = (now, flatten(m))


def _known(anilist_ids) -> dict[int, dict | None]:
    """`links_for`, or nothing known when AniList can't be reached. A refusal is remembered for a
    minute: asking again for every row held LCARS for 21 s (2026-12-24)."""
    global _refused_at
    ids = [int(i) for i in anilist_ids if i is not None]
    if _wanted is not None or time.time() - _refused_at < 60:
        now = time.time()
        missing = [i for i in ids if i not in _cache or now - _cache[i][0] > _TTL]
        if missing:
            if _wanted is not None:
                _wanted.update(missing)
            return {}
    try:
        return links_for(ids)
    except anilist_client.AniListError:
        _refused_at = time.time()
        return {}


_refused_at = 0.0
_wanted: set[int] | None = None


async def without_waiting(work, seconds: float = 12):
    """Runs `work()` (it reads the database, so in this thread) without ever waiting for AniList in
    it: what it lacked is fetched in another thread, then it runs again, a few rounds at most.
    What AniList has not told by then counts as unknown."""
    global _wanted
    until, before = time.monotonic() + seconds, None
    while True:
        _wanted = set()
        try:
            result = work()
        finally:
            missing, _wanted = _wanted, None
        left = until - time.monotonic()
        if not missing or missing == before or left <= 0 or time.time() - _refused_at < 60:
            return result
        before = missing
        await asyncio.wait({asyncio.create_task(asyncio.to_thread(_fetch, missing))}, timeout=left)


def _fetch(ids) -> None:
    global _refused_at
    try:
        links_for(ids)
    except anilist_client.AniListError:
        _refused_at = time.time()


# ── 1. which show ───────────────────────────────────────────────────────


def _holder(conn, anilist_id: int, exclude: str | None):
    """(show row, season row | None) that holds an AniList entry; skipped shows count too."""
    z = add_check._season_by_list_id(conn, anilist_id, None, exclude)
    if z is not None and z["show_id"]:
        season = conn.execute("SELECT * FROM season WHERE id = ?", (z["id"],)).fetchone()
        show_id = z["show_id"]
    else:
        row = conn.execute(
            "SELECT show_id FROM show_external_id WHERE service = 'anilist' AND external_id = ?",
            (str(anilist_id),)).fetchone()
        if row is None:
            return None
        season, show_id = None, row[0]
    show = conn.execute("SELECT * FROM show WHERE id = ?", (show_id,)).fetchone()
    if show is None or not (show["tracked"] or show["status"] == "skipped"):
        return None
    return show, season


def _find_show(conn, c, link, *, exclude=None, index=None, also=()):
    """(show, the season it follows | None, how, in words). how: prequel | id | title."""
    ids, seen = list((link or {}).get("prequels") or []), set()
    for _hop in range(3):  # its prequel may be a special LCARS doesn't hold: look one further back
        for i in ids:
            found = _holder(conn, i, exclude)
            if found:
                return (*found, "prequel", "AniList says it follows it")
        seen.update(ids)
        ids = [p for v in _known(ids).values() if v for p in v["prequels"] if p not in seen]
        if not ids:
            break
    for show in also:
        return show, None, "id", "its TVDB id is this show's"
    index = title_index(conn) if index is None else index
    hits: set[str] = set()
    for t in [*c.titles, *((link or {}).get("titles") or [])]:
        hits |= index.get(split_title(t)[0], set())
    rows = [conn.execute("SELECT * FROM show WHERE id = ?", (i,)).fetchone() for i in hits]
    tracked = [r for r in rows if r["tracked"]]
    rows = tracked or rows
    if len(rows) == 1:
        return rows[0], None, "title", "it has the same title"
    return None


# ── 2. which season ─────────────────────────────────────────────────────


def _day(ep):
    return dt.date.fromisoformat(ep["air_date_utc"][:10]) if ep["air_date_utc"] else None


def _special_on(conn, show_id: str, start):
    """The show's special level with no list entry yet whose episode aired on `start` (a day either
    way: AniList, Japan and UTC do not name a late-night slot's day alike)."""
    if start is None:
        return None
    for z in conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'special' AND anilist_id IS NULL"
        " AND mal_id IS NULL AND abs_start IS NOT NULL", (show_id,)):
        eps = conn.execute(
            "SELECT air_date_utc FROM episode WHERE show_id = ? AND absolute_number BETWEEN ? AND"
            " ? ORDER BY absolute_number", (show_id, z["abs_start"], z["abs_end"])).fetchall()
        if eps and _day(eps[0]) and abs((_day(eps[0]) - start).days) <= 1:
            return z
    return None


def _seasons(conn, show_id: str) -> tuple[dict, dict]:
    """({TVDB season number: level}, {number: its regular episodes}), season 0 apart."""
    levels = {z["season_number"]: z for z in conn.execute(
        "SELECT * FROM season WHERE show_id = ? AND kind = 'tvdb_season' AND season_number > 0"
        " ORDER BY season_number", (show_id,))}
    eps: dict[int, list] = {}
    for e in air_sources.source_dated(conn, conn.execute(
        "SELECT id, season, absolute_number, air_date_utc, air_date_source FROM episode"
        " WHERE show_id = ? AND season > 0 AND kind = 'regular' ORDER BY season, episode",
        (show_id,))):
        eps.setdefault(e["season"], []).append(e)
    return levels, eps


def _entries_on(conn, level) -> list[int | None]:
    """The AniList ids on a season and its parts (None = a MAL-only one)."""
    return [r["anilist_id"] for r in conn.execute(
        "SELECT anilist_id FROM season WHERE (id = ? OR (parent_id = ? AND kind = 'part'))"
        " AND (anilist_id IS NOT NULL OR mal_id IS NOT NULL)", (level["id"], level["id"]))]


def _misplaced(conn, show_id: str, level, eps: dict, facts: dict):
    """The special level a season's entry really belongs to, when the season number is only held by
    a special: no episodes there, and the special's own episode is known elsewhere (R1.10a)."""
    if level is None or eps.get(level["season_number"]) or level["anilist_id"] is None:
        return None
    if conn.execute("SELECT 1 FROM season WHERE parent_id = ? UNION ALL SELECT 1 FROM season_span"
                    " WHERE season_id = ?", (level["id"], level["id"])).fetchone():
        return None
    f = facts.get(level["anilist_id"])
    if f is None or f["format"] not in _PIECES:
        return None
    return _special_on(conn, show_id, f["start"])


def _aired_before(eps: list, link) -> bool:
    """These episodes are an older season's: all of them aired before the entry starts."""
    days = [_day(e) for e in eps]
    if not link or not days or None in days:
        return False
    if link["start"]:
        return max(days) < link["start"] - dt.timedelta(days=2)
    return bool(link["start_year"]) and max(days).year < link["start_year"]


def _place(conn, c, show, prequel, link, how: str) -> dict | None:
    levels, eps = _seasons(conn, show["id"])
    on = {n: _entries_on(conn, z) for n, z in levels.items()}
    facts = _known([c.anilist_id, *[i for ids in on.values() for i in ids]])
    if link and link["format"] in _PIECES:
        if how == "title":
            return None
        z = _special_on(conn, show["id"], link["start"])
        return {"kind": "special", "season": None, "level": z["id"] if z else None,
                "why": "it is a special, not a season", "moves": None}
    marks = [split_title(t) for t in [*c.titles, *((link or {}).get("titles") or [])]]
    named = next((s for _b, s, _p in marks if s), None)
    part = next((p for _b, _s, p in marks if p and p > 1), None)
    pieces = {n: z for n, level in levels.items()
              if (z := _misplaced(conn, show["id"], level, eps, facts)) is not None}

    def season(n, why):
        z = levels.get(n)
        return {"kind": "season", "season": n, "level": z["id"] if z else None, "why": why,
                "moves": None}

    # its episodes are known: their season is its season (the start date, or exactly its count)
    if c.anilist_id is not None and facts.get(c.anilist_id):
        pl = level_reconcile.place_entry(conn, show["id"], c.anilist_id, lambda _ids: facts)
        n = pl["season"]
        if n is not None and (pl["how"] == "start" or not _aired_before(eps[n], link)):
            dated = all(e["air_date_utc"] for e in eps[n])
            if pl["how"] == "start":
                why = f"season {n} has an episode on its first day, {pl['start']}"
            else:
                why = f"season {n} has exactly {pl['count']} episodes left for it"
            if pl["how"] == "start" or dated:
                return {**season(n, why), "kind": "part" if on.get(n) else "season"}

    held = [n for n in levels if on[n] and n not in pieces]
    after = prequel["season_number"] if prequel is not None and prequel["season_number"] else None
    if after not in held:
        after = max(held, default=0)
    if after:
        if part:
            return {**season(after, f"it is part {part} of a season"), "kind": "part"}
        counts = [(facts.get(i) or {}).get("episodes") for i in on[after]]
        if all(counts):
            free = eps.get(after, [])[sum(counts):]
            if len(free) >= _MIN_FREE and not _aired_before(free, link):
                return {**season(after, f"season {after} still has {len(free)} episodes that belong"
                                        " to no entry"), "kind": "part"}
    n = after + 1
    while n in levels and n not in pieces and (on[n] or _aired_before(eps.get(n, []), link)):
        n += 1
    if how == "title" and not named and n not in levels:
        return None  # the same title and nothing waiting for it: it may be a remake
    empty = n in levels and n not in pieces
    if after:
        why = f"next after season {after} in episode order"
    else:
        why = f"season {n} has no AniList entry yet"
    if after and empty:
        why += f"; season {n} is already there, empty"
    if named and named != n:
        why += f" (AniList calls it season {named})"
    out = season(n, why)
    if n in pieces:
        f = facts[levels[n]["anilist_id"]]
        out["moves"] = (f"“{f['title']}” ({(f['format'] or '').lower()}, {f['episodes'] or '?'}"
                        f" episode) now holds season {n}. It moves to its own place,"
                        f" episode {pieces[n]['abs_start']:g}, and keeps its status and score.")
    return out


# ── what you dropped or skipped ─────────────────────────────────────────

_STOPPED = ("paused", "dropped", "skipped")  # R2.16


def stopped(conn, show, season=None) -> dict | None:
    """{"what", "status"} when the user stopped this show, or the full season `season` of it: the
    whole show paused, dropped or skipped, or a TVDB season (never season 0, never a special) so
    marked, with no later season still followed. None otherwise."""
    if season is not None and season["kind"] in ("tvdb_season", "part") \
            and (season["season_number"] or 0) > 0 and season["status"] in _STOPPED:
        later = conn.execute(
            "SELECT 1 FROM season WHERE show_id = ? AND kind = 'tvdb_season' AND season_number > ?"
            " AND status NOT IN ('paused', 'dropped', 'skipped')",
            (show["id"], season["season_number"]))
        if later.fetchone() is None:
            return {"what": f"season {season['season_number']}", "status": season["status"]}
    if show["status"] in _STOPPED:
        return {"what": None, "status": show["status"]}
    return None


REVIEW = "follows_stopped"
CHOICES = ["yes_add_season", "no_skip_entry", "remove_entry", "add_as_other_show"]


def open_review(conn, c, place: dict, status: str) -> tuple[str, str]:
    """An entry that continues something the user dropped or skipped is never added without asking:
    the question stays in Reviews until it is answered. Returns (the review's id, the question)."""
    from lcars import reviews

    s = place["stopped"]
    title = place.get("title") or (c.titles[0] if c.titles else f"AniList {c.anilist_id}")
    what = f"{place['showTitle']} {s['what']}" if s["what"] else place["showTitle"]
    question = (f"You marked {what} as {s['status']}, and “{title}” continues it."
                f" Are you sure you want to add it as {status}?")
    key = f"anilist:{c.anilist_id}" if c.anilist_id is not None else f"mal:{c.mal_id}"
    reviews.open_review(
        conn, "show", key, REVIEW, "add", question, CHOICES,
        {"anilist_id": c.anilist_id, "mal_id": c.mal_id, "titles": c.titles, "title": title,
         "status": status, "place": place, "question": question}, show_id=place["showId"])
    row = conn.execute(
        "SELECT id FROM pending_review WHERE entity_type = 'show' AND entity_id = ? AND field = ?"
        " AND resolved_at IS NULL", (key, REVIEW)).fetchone()
    return row[0], question


def in_review(conn) -> set[int]:
    """The AniList ids whose question is waiting in Reviews."""
    return {int(r[0][8:]) for r in conn.execute(
        "SELECT entity_id FROM pending_review WHERE field = ? AND resolved_at IS NULL"
        " AND entity_id LIKE 'anilist:%'", (REVIEW,))}


def _answered(conn, anilist_id, choice: str) -> bool:
    """Was `choice` the last answer to this entry's question?"""
    row = conn.execute(
        "SELECT resolution_note FROM pending_review WHERE field = ? AND entity_id = ? AND"
        " resolved_at IS NOT NULL ORDER BY resolved_at DESC LIMIT 1",
        (REVIEW, f"anilist:{anilist_id}")).fetchone()
    from lcars import reviews

    return row is not None and (row[0] or "").startswith(reviews.LABELS[choice])


def answer_review(conn, payload: dict, choice: str, client: str) -> str:
    """Carries out the answer; returns what was done, in words."""
    from lcars import list_sync, reviews, shows, sonarr_sync

    c = add_check.Candidate(add_check.USER, anilist_id=payload.get("anilist_id"),
                            mal_id=payload.get("mal_id"), titles=payload.get("titles") or [])
    place, status = payload["place"], payload.get("status") or "planned"
    if choice == "remove_entry":
        return "nothing was added or kept"
    held = add_check._season_by_list_id(conn, c.anilist_id, c.mal_id)
    if held is not None:
        raise reviews.ReviewError("LCARS has this entry already — remove this question instead")
    if choice == "no_skip_entry":
        shows.skip_show(conn, {
            "media_shape": "episodic", "tracking_space": "anime", "primary_title": "romaji",
            "title_romaji": payload["title"], "anilist_id": c.anilist_id, "mal_id": c.mal_id})
        return "skipped"
    if choice == "add_as_other_show" or place["kind"] == "wait":
        season_id = add_check.create_individual_season(conn, c, status)
        list_sync.push(conn, season_id)
        return "kept in the List's “waiting for TVDB” section"
    show = conn.execute("SELECT * FROM show WHERE id = ?", (place["showId"],)).fetchone()
    today = propose(conn, c, also=(show,)) if show is not None else None
    if today is not None and today.get("unsure"):
        raise reviews.ReviewError("AniList can't be reached right now, so the season can't be"
                                  " checked. The question stays here: try again in a minute")
    if today is not None and any(today[k] != place[k] for k in ("showId", "kind", "season")):
        key = f"anilist:{c.anilist_id}" if c.anilist_id is not None else f"mal:{c.mal_id}"
        conn.execute("UPDATE pending_review SET payload = ? WHERE field = ? AND entity_id = ? AND"
                     " resolved_at IS NULL",
                     (json.dumps({**payload, "place": {**place, **today}}), REVIEW, key))
        conn.commit()
        raise reviews.ReviewError(
            "since the question was asked, LCARS sees another place for it: reload Reviews and"
            f" look again ({today['kind']} {today['season'] or ''} of {today['showTitle']})")
    try:
        season_id = apply(conn, c, place["showId"], place["kind"], place["season"])
    except Refused as e:
        raise reviews.ReviewError(str(e)) from None
    fx = status_rules.set_level_status(conn, season_id, status, client, confirmed=True)
    fx.merge(status_rules.follow_part_again(conn, season_id, client))
    for sid in {season_id, *(sid for sid, _old, _new in fx.seasons)}:
        list_sync.push(conn, sid)
    sonarr_sync.apply(conn, fx.seasons)
    return f"added to {place['showTitle']}"


# ── skipped by itself: what continues something you stopped (R2.16) ─────


def forget_skip(conn, anilist_id, mal_id) -> None:
    """You want an entry you (or R2.16) had skipped: its skip record no longer counts."""
    for service, value in (("anilist", anilist_id), ("mal", mal_id)):
        if value is not None:
            conn.execute(
                "UPDATE show SET status = 'planned', updated_at = ? WHERE tracked = 0 AND status ="
                " 'skipped' AND id IN (SELECT show_id FROM show_external_id WHERE service = ? AND"
                " external_id = ?)", (util.now_utc_iso(), service, str(value)))


def skip_facts_needed(conn, media_list: list[dict]) -> list[int]:
    """The AniList ids `auto_skip` reads for these entries, so they can be fetched beforehand."""
    ids = []
    for m in media_list:
        ids.append(m["id"])
        hit = next((h for i in prequel_ids(m) if (h := _holder(conn, i, None))), None)
        if hit and hit[0]["tracked"]:
            for level in _seasons(conn, hit[0]["id"])[0].values():
                ids += [i for i in _entries_on(conn, level) if i is not None]
    return ids


def auto_skip(conn, media_list: list[dict]) -> list[int]:
    """Entries AniList links to a show you dropped or skipped, or to a full season you skipped, are
    recorded as skipped (user 12-24, R2.16), so you can see them and un-skip them. On a show you
    track the entry becomes its next season, skipped; where that would split or move something, or
    the show is itself only a skip record, the entry gets a skip record of its own. Never asks
    AniList: an entry whose facts aren't known yet is done on the next visit."""
    from lcars import shows, sonarr_sync

    done = []
    for m in media_list:
        if any(i not in _cache for i in skip_facts_needed(conn, [m])):
            continue
        if _answered(conn, m["id"], "remove_entry"):
            continue  # you said to keep nothing of it
        link = flatten(m)
        c = add_check.Candidate(add_check.USER, anilist_id=m["id"], mal_id=m.get("idMal"),
                                titles=link["titles"])
        if add_check._season_by_list_id(conn, c.anilist_id, c.mal_id) is not None:
            continue
        try:
            place = propose(conn, c)
            if place is None or not place["stopped"] or place.get("unsure"):
                continue
            if place["kind"] == "season" and not place["moves"]:
                level = apply(conn, c, place["showId"], "season", place["season"], by_you=False)
                sonarr_sync.apply(conn, status_rules.skip_new_level(conn, level).seasons)
            else:
                t = m.get("title") or {}
                name = t.get("romaji") or link["title"]
                shows.skip_show(conn, {
                    "media_shape": "episodic", "tracking_space": "anime",
                    "primary_title": "romaji", "title_romaji": name,
                    "title_english": t.get("english"), "title_native": t.get("native"),
                    "anilist_id": c.anilist_id, "mal_id": c.mal_id})
            conn.commit()
            done.append(m["id"])
        except Exception:  # one odd entry must not break the page
            conn.rollback()
            log.exception("could not skip AniList %s", m["id"])
    return done


# ── the proposal ────────────────────────────────────────────────────────


def _name(show) -> str:
    return add_check._show_titles(show)[0]


def with_anilist_id(c) -> None:
    """A MAL-only entry (AniList was down) gets its AniList id from Fribb, when it has one."""
    if c.anilist_id is None and c.mal_id is not None:
        try:
            found = fribb.resolve_ids_for_mal(
                fribb.build_mal_index(fribb.load_dataset(max_age=float("inf"))), c.mal_id)
        except Exception:
            return
        if found.get("anilist_id"):
            c.anilist_id = int(found["anilist_id"])


def propose(conn, c, *, exclude=None, index=None, also=()) -> dict | None:
    """The place this entry should take, or None when LCARS knows no show it continues.
    `exclude`: the waiting season it is now. `also`: shows an id already ties it to."""
    link = _known([c.anilist_id]).get(c.anilist_id) if c.anilist_id is not None else None
    found = _find_show(conn, c, link, exclude=exclude, index=index, also=also)
    if found is None:
        return None
    show, prequel, how, said = found
    out = {"showId": show["id"], "showTitle": _name(show), "how": how,
           "title": (link or {}).get("title") or (c.titles[0] if c.titles else None),
           "followsStatus": prequel["status"] if prequel is not None else show["status"]}
    if not show["tracked"]:
        return {**out, "kind": "wait", "season": None, "level": None, "moves": None, "why": said,
                "stopped": stopped(conn, show, prequel)}
    place = _place(conn, c, show, prequel, link, how)
    if place is None:
        return None
    _levels, _eps = _seasons(conn, show["id"])
    ids = [c.anilist_id, *[i for z in _levels.values() for i in _entries_on(conn, z)]]
    ids = [i for i in ids if i is not None]
    unsure = None if _known(ids) or not ids else \
        "AniList can't be reached right now, so the season could not be checked against episode" \
        " dates. Look at the number before you say yes, or try again in a minute."
    return {**out, **place, "why": f"{said}; {place['why']}", "unsure": unsure,
            "stopped": stopped(conn, show, prequel) or level_stopped(conn, show, place["level"])}


def level_stopped(conn, show, level_id) -> dict | None:
    """The season it would fill (or be a part of) is itself one you dropped or skipped."""
    level = conn.execute("SELECT * FROM season WHERE id = ?", (level_id,)).fetchone()
    return stopped(conn, show, level) if level is not None else None


def follows(conn, media_list: list[dict]) -> dict[int, dict]:
    """Discover's label: {AniList id: {show_id, title, status}} of the show each entry continues.
    Only what the page already fetched is read: no further AniList request."""
    index = title_index(conn)
    out = {}
    for m in media_list:
        hit = next((h for i in prequel_ids(m) if (h := _holder(conn, i, None))), None)
        by_link = hit is not None
        if hit is None:
            t = m.get("title") or {}
            ids: set[str] = set()
            for name in (t.get("english"), t.get("romaji"), t.get("native")):
                if name:
                    ids |= index.get(split_title(name)[0], set())
            if len(ids) != 1:
                continue
            hit = conn.execute("SELECT * FROM show WHERE id = ?", (ids.pop(),)).fetchone(), None
        show, season = hit
        s = stopped(conn, show, season)
        out[m["id"]] = {"show_id": show["id"], "title": _name(show),
                        "status": s["status"] if s else season["status"]
                        if season is not None and season["status"] else show["status"],
                        # AniList's own link only: the same title may be another show, so that one
                        # is offered and asked about, not hidden
                        "stopped": bool(s) and by_link}
    return out


def suggestions(conn) -> list[dict]:
    """One proposal per waiting season that has one (the List page's waiting section)."""
    rows = conn.execute("SELECT * FROM season WHERE kind = 'individual_season'").fetchall()
    known = _known([r["anilist_id"] for r in rows])  # one request for all of them
    index = title_index(conn)
    out = []
    for r in rows:
        c = add_check.Candidate(add_check.USER, anilist_id=r["anilist_id"], mal_id=r["mal_id"],
                                titles=[r["label"]] if r["label"] else [])
        try:
            p = None if _answered(conn, c.anilist_id, "add_as_other_show") \
                else propose(conn, c, exclude=r["id"], index=index)
            if p is not None and p.get("unsure"):
                p = None  # nothing is suggested on half the facts; the next visit asks again
        except Exception:  # one odd entry must not take the others' suggestions away
            log.exception("no suggestion for waiting season %s", r["id"])
            p = None
        if p is not None:  # the names the GraphQL type reads
            p.update(show_id=p["showId"], show_title=p["showTitle"],
                     follows_status=p["followsStatus"],
                     stopped_status=(p["stopped"] or {}).get("status"))
        title = (known.get(r["anilist_id"]) or {}).get("title") or r["label"]
        out.append({"season_id": r["id"], "title": title, "place": p})
    return out


# ── carrying it out ─────────────────────────────────────────────────────


def _move_piece(conn, level, special) -> None:
    """The special leaves the season number for its own level, status, score and history too."""
    from lcars import season_ranges, tvdb_vetting

    now = util.now_utc_iso()
    others = conn.execute(
        "SELECT service, external_id, name, url, created_at FROM season_external_id"
        " WHERE season_id = ? AND service NOT IN ('anilist', 'mal')", (level["id"],)).fetchall()
    tvdb_vetting._merge_into(conn, level["id"], special["id"])
    conn.execute(
        "UPDATE season SET anilist_id = ?, mal_id = ?, source = ?, matched = 1,"
        " manual_override = 1, list_sync = ?, completed_at = COALESCE(completed_at, ?),"
        " updated_at = ? WHERE id = ?",
        (level["anilist_id"], level["mal_id"], level["source"], level["list_sync"],
         level["completed_at"], now, special["id"]))
    season_ranges.upsert_season_external_id(
        conn, special["id"], level["anilist_id"], level["mal_id"], now)
    conn.executemany(
        "INSERT OR IGNORE INTO season_external_id (season_id, service, external_id, name, url,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?)", [(special["id"], *tuple(o)) for o in others])


def apply(conn, c, show_id: str, kind: str, season: int | None, *, waiting=None,
          by_you: bool = True) -> str:
    """Attaches the entry where you said: `kind` season | part | special of a tracked show.
    `waiting`: the waiting season it was; its status, score and history go with it. Returns the
    level's id; the caller sets a status and commits. Raises Refused."""
    from lcars import tvdb_vetting

    show = conn.execute("SELECT * FROM show WHERE id = ? AND tracked = 1", (show_id,)).fetchone()
    if show is None:
        raise Refused("LCARS doesn't follow that show")
    held = add_check._season_by_list_id(conn, c.anilist_id, c.mal_id, waiting)
    if held is not None:
        raise Refused("LCARS already has this entry")
    levels, eps = _seasons(conn, show_id)
    title = _name(show)
    if kind == "special":
        link = _known([c.anilist_id]).get(c.anilist_id) if c.anilist_id is not None else None
        z = _special_on(conn, show_id, link["start"]) if link else None
        d = add_check.Decision("link_season", show_id, z["id"]) if z is not None \
            else add_check.Decision("special", show_id, season_number=0)
    elif kind in ("season", "part"):
        if season is None or season < 1:
            raise Refused("say which season: a whole number, 1 or more")
        level = levels.get(season)
        entries = _entries_on(conn, level) if level is not None else []
        if level is None:
            if kind == "part":
                raise Refused(f"{title} has no season {season} to add a part to")
            if season > max(levels, default=0) + 1:
                raise Refused(f"{title} has no season {season - 1} yet (R1.9a)")
            d = add_check.Decision("new_season", show_id, season_number=season)
        elif not entries:
            d = add_check.Decision("link_season", show_id, level["id"], season_number=season)
        elif kind == "part":
            d = add_check.Decision("part", show_id, level["id"], season_number=season)
        else:
            special = _misplaced(conn, show_id, level, eps, _known(entries))
            if special is None:
                raise Refused(f"season {season} of {title} already has its own AniList entry —"
                              " choose “another part of season”, or another number")
            _move_piece(conn, level, special)
            d = add_check.Decision("new_season", show_id, season_number=season)
    else:
        raise Refused(f"unknown place: {kind}")
    target = add_check.apply_decision(conn, d, c)
    if by_you:
        conn.execute("UPDATE season SET list_sync = 1, manual_override = 1, matched = 1"
                     " WHERE id = ?", (target,))
        forget_skip(conn, c.anilist_id, c.mal_id)
    if waiting:
        src = conn.execute("SELECT * FROM season WHERE id = ?", (waiting,)).fetchone()
        tvdb_vetting._merge_into(conn, waiting, target)
        now = util.now_utc_iso()
        conn.execute("UPDATE season SET completed_at = COALESCE(completed_at, ?) WHERE id = ?",
                     (src["completed_at"], target))
        conn.execute(
            "UPDATE pending_review SET resolved_at = ?, resolution_note = ? WHERE entity_type ="
            " 'season' AND entity_id = ? AND field = 'tvdb_link' AND resolved_at IS NULL",
            (now, f"attached by you to {title}", target))
    status_rules.recompute_show(conn, show_id, status_rules.AUTO)
    return target


def preview(conn, season_id: str, tvdb_id: int, season: int | None) -> dict:
    """What typing this TVDB id on a waiting season would do, before anything is done."""
    from lcars import tvdb_vetting

    indiv = conn.execute("SELECT * FROM season WHERE id = ? AND kind = 'individual_season'",
                         (season_id,)).fetchone()
    if indiv is None:
        raise Refused("this isn't waiting any more")
    facts = tvdb_vetting.tvdb_facts(conn, tvdb_id)
    show = add_check._tracked_show_for_tvdb(conn, tvdb_id)
    if facts is None and show is None:
        raise Refused(f"TVDB {tvdb_id}: no such show, or Sonarr can't be reached")
    link = _known([indiv["anilist_id"]]).get(indiv["anilist_id"]) or {}
    title = _name(show) if show is not None else facts["title"]
    year = f" ({facts['year']})" if facts and facts["year"] else ""
    if link.get("format") in _PIECES:
        does = "is added to it as a special" if show is not None else \
            "is added to it as a special, and the show is added to LCARS and Sonarr"
        return {"title": f"{title}{year}", "effect": does, "ok": True}
    if show is None:
        numbers = facts["seasons"] or [1]
        n = season or (numbers[0] if len(numbers) == 1 else None)
        if n is None:
            return {"title": f"{title}{year}", "ok": False,
                    "effect": f"TVDB has seasons {', '.join(map(str, numbers))}: type which one"}
        return {"title": f"{title}{year}", "ok": True,
                "effect": f"becomes season {n}, and the show is added to LCARS and Sonarr"}
    levels, _eps = _seasons(conn, show["id"])
    empty = [n for n, z in levels.items() if not _entries_on(conn, z)]
    n = season or (empty[0] if len(empty) == 1 else None)
    if n is None:
        return {"title": f"{title}{year}", "ok": False,
                "effect": "you already follow it: type which season this is"}
    if n not in levels:
        does = f"becomes a new season {n}"
    elif n in empty:
        does = f"fills season {n}, which is there without an AniList entry"
    else:
        does = f"becomes another part of season {n} (the season is split into parts)"
    return {"title": f"{title}{year}", "ok": True,
            "effect": f"{does}. You already follow this show"}
