"""Content badges (user 2027-01-02): what is in a show or film, to choose by mood.

An icon is rough; behind it are its reasons, about twenty in all. Anime: AniList's tags and genres,
MAL's genres and rating, season by season. Everything: the votes of Does the Dog Die
(ddd_client.py), for the title as a whole; on anime they add to the two others (user 2027-01-02),
and are the only word on flashing lights. Films: TMDB's keywords for a scene after the credits.
Everything: Wikidata for the Bechdel test.

Who is asked when (the user's order for Does the Dog Die, adjusted to its terms): what airs now
every two weeks, then what is to come, then the rest still to watch every four; a finished title
once, after all the others, then when its page is opened. Its answers go after 30 days. AniList and
MAL are asked again about finished anime after six months, when nothing else waits.

What stays is the user's own word: a badge set by hand, or validated in the weekly review (user
2027-01-02), is never changed here, and only the icon is kept of it. Later answers can add a badge
to a validated title; it waits for the next review.
"""

import json
import logging
import time
from functools import partial

import httpx

from lcars import (
    anilist_client,
    config,
    ddd_client,
    list_page,
    mal_client,
    tmdb_client,
    util,
)

log = logging.getLogger(__name__)

# In the order they are shown.
BADGES = {
    "sexual_violence": "Sexual violence", "porn": "Porn", "gore": "Full gore",
    "psychological": "Psychological", "erotic": "Erotic", "nudity": "Nudity",
    "violence": "Violence", "sad": "Sad", "happy": "Happy", "ecchi": "Ecchi",
    "flashing": "Flashing lights", "after_credits": "After the credits", "bechdel": "Bechdel test",
}
SPOILERS = {"suicide", "animal death", "sad ending"}
AIRING_DAYS, REST_DAYS, KEEP_DAYS, ONCE_MORE_DAYS = 14, 28, 30, 28
OLD_DAYS, OLD_BATCH = 182, 2  # finished anime: asked again after, and how many an hour
REVIEW_DAYS, REVIEW_EVERY = 14, 7  # a badge this old is to be validated; the reminder, weekly
DDD_BATCH, MAL_BATCH, TMDB_BATCH = 12, 20, 10  # two requests a new title, 30 a minute
DDD_KEEP = 500  # of the 5,000 a month: for the pages opened and the refresh button
DDD_KEEP_ONCE = 1000  # where the one pass over the finished titles stops until the next month

ON, PALE, LISTED = 2, 1, 0
Row = tuple[str, str, str | None, int]  # badge, reason, level, lights


# ── What each source says → rows ───────────────────────────────────────────────


def from_anilist(media: dict) -> list[Row]:
    tags = {t["name"]: t.get("rank") or 0 for t in media.get("tags") or []}
    genres = set(media.get("genres") or [])
    out: list[Row] = []

    def tag(name, badge, reason, least=1, lights=ON):
        if tags.get(name, 0) >= least:
            out.append((badge, reason, None, lights))

    if "Hentai" in genres:
        out.append(("porn", "made as pornography", None, ON))
    elif media.get("isAdult"):
        out.append(("erotic", "sexual scenes", None, ON))
    if "Ecchi" in genres:
        out.append(("ecchi", "teasing and suggestive poses", None, ON))
    tag("Nudity", "nudity", "nude scenes", 50)
    tag("Rape", "sexual_violence", "sexual assault", 20)
    tag("Gore", "gore", "graphic gore", 60)
    if 0 < tags.get("Gore", 0) < 60:
        out.append(("violence", "blood", None, ON))
    tag("Torture", "gore", "torture")
    tag("Cannibalism", "gore", "cannibalism", 60)
    tag("Body Horror", "gore", "body horror", 60)
    tag("Suicide", "psychological", "suicide")
    tag("Bullying", "psychological", "bullying")
    tag("Brainwashing", "psychological", "brainwashing")
    tag("Tragedy", "sad", "tragedy", 60)
    if "Comedy" in genres:
        out.append(("happy", "comedy", None, ON))
    return out


def from_mal(details: dict) -> list[Row]:
    genres = {g.get("name") for g in details.get("genres") or []}
    rating = details.get("rating")
    out: list[Row] = []
    if "Hentai" in genres or rating == "rx":
        out.append(("porn", "made as pornography", None, ON))
    elif "Erotica" in genres:
        out.append(("erotic", "sexual scenes", None, ON))
    if "Ecchi" in genres:
        out.append(("ecchi", "teasing and suggestive poses", None, ON))
    if "Gore" in genres:
        out.append(("gore", "graphic gore", None, ON))
    if rating == "r":
        out.append(("violence", "rated for violence", None, ON))
    return out


_VIOLENCE = {232: "gun violence", 343: "stabbing", 321: "beating", 219: "domestic violence"}
_GRAPHIC = {203: "torture", 296: "body horror", 331: "decapitation", 254: "cannibalism",
            200: "mutilation", 171: "mutilation", 361: "mutilation"}
_MIND = {187: "suicide", 199: "self-harm", 218: "child abuse", 416: "brainwashing"}
_MIND_LISTED = {237: "gaslighting", 403: "emotional abuse"}


def from_ddd(topics: dict[int, dict]) -> list[Row]:
    """A yes needs five votes and twice as many yes as no. Tuned on 50 titles (2027-01-02):
    voters call the blood of most crime series excessive, so full gore needs three graphic things
    with it; "implied" sexual assault is said of Jurassic Park too, so its icon is pale."""
    def yes(topic, votes=5, times=2):
        t = topics.get(topic)
        return bool(t) and t["yes"] + t["no"] >= votes and t["yes"] >= times * t["no"]

    def level(topic):
        word = (topics.get(topic) or {}).get("level")
        return word.lower() if word else None

    found: dict[tuple[str, str], tuple[str | None, int]] = {}

    def add(badge, which, lights):
        for t, reason in which.items():
            if yes(t):
                old = found.get((badge, reason))
                found[badge, reason] = (level(t) or (old and old[0]), lights)

    if yes(279):
        add("nudity", {279: "nude scenes", 197: "sexual content"}, ON)
    if yes(182, votes=10):
        pale = level(182) in ("mentioned", "implied")
        add("sexual_violence", {182: "sexual assault"}, PALE if pale else ON)
    if yes(188) or sum(yes(t) for t in _VIOLENCE) >= 2:
        add("violence", {188: "blood", **_VIOLENCE}, ON)
    if level(188) == "excessive" and yes(188) and sum(yes(t) for t in _GRAPHIC) >= 3:
        add("gore", _GRAPHIC, ON)
        add("gore", {189: "animal death"}, LISTED)
    if any(yes(t) for t in _MIND):
        add("psychological", _MIND, ON)
        add("psychological", _MIND_LISTED, LISTED)
    if yes(222):
        add("sad", {222: "sad ending"}, ON)
    if yes(167, votes=10, times=4):
        add("flashing", {167: "flashing lights or images"}, ON)
    if yes(346):
        add("after_credits", {346: "a scene after the credits"}, ON)
    return [(b, r, lv, lights) for (b, r), (lv, lights) in found.items()]


def from_keywords(names: set[str]) -> list[Row]:
    out: list[Row] = []
    if "aftercreditsstinger" in names:
        out.append(("after_credits", "a scene after the credits", None, ON))
    if "duringcreditsstinger" in names:
        out.append(("after_credits", "a scene during the credits", None, ON))
    return out


# ── Keeping them ───────────────────────────────────────────────────────────────


def store(conn, show_id: str, entry: int, source: str, rows: list[Row], ref=None) -> None:
    now = util.now_utc_iso()
    if not conn.execute("SELECT 1 FROM show WHERE id = ?", (show_id,)).fetchone():
        return  # removed while the source was being asked
    since = dict(conn.execute("SELECT badge, MIN(first_at) FROM content_badge WHERE show_id = ?"
                              " GROUP BY badge", (show_id,)).fetchall())
    conn.execute("DELETE FROM content_badge WHERE show_id = ? AND entry = ? AND source = ?",
                 (show_id, entry, source))
    conn.executemany(
        "INSERT OR REPLACE INTO content_badge (show_id, entry, source, badge, reason, level,"
        " spoiler, lights, fetched_at, first_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(show_id, entry, source, b, r, lv, r in SPOILERS, lights, now, since.get(b) or now)
         for b, r, lv, lights in rows])
    conn.execute("INSERT OR REPLACE INTO content_badge_check (show_id, entry, source, ref,"
                 " checked_at) VALUES (?, ?, ?, ?, ?)", (show_id, entry, source, ref, now))


def drop_old(conn) -> None:
    conn.execute("DELETE FROM content_badge WHERE source = 'ddd' AND fetched_at < ?",
                 (util.utc_iso_offset(-KEEP_DAYS),))


def of_show(conn, show_id: str) -> list[dict]:
    """The badges of a show, all its seasons together, in the order they are shown."""
    found: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT * FROM content_badge WHERE show_id = ?"
            " AND (source <> 'ddd' OR fetched_at >= ?) ORDER BY lights DESC, rowid",
            (show_id, util.utc_iso_offset(-KEEP_DAYS))):
        b = found.setdefault(r["badge"], {"lights": 0, "reasons": {}, "since": r["first_at"]})
        b["lights"] = max(b["lights"], r["lights"])
        b["since"] = min(b["since"], r["first_at"])
        old = b["reasons"].get(r["reason"])
        if old:
            old["level"] = old["level"] or r["level"]
            old["sources"].add(r["source"])
        else:
            b["reasons"][r["reason"]] = {
                "reason": r["reason"], "level": r["level"], "spoiler": bool(r["spoiler"]),
                "sources": {r["source"]}}
    show = conn.execute(
        "SELECT genres_raw, tracking_space, (SELECT MIN(checked_at) FROM content_badge_check"
        " WHERE show_id = show.id) AS looked_up FROM show WHERE id = ?", (show_id,)).fetchone()
    if show and show["tracking_space"] == "tv" and "Comedy" in json.loads(
            show["genres_raw"] or "[]"):
        since = show["looked_up"] or util.now_utc_iso()
        found.setdefault("happy", {"lights": ON, "since": since, "reasons": {
            "comedy": {"reason": "comedy", "level": None, "spoiler": False,
                       "sources": {"tmdb"}}}})
    hand = {r["badge"]: r for r in conn.execute(
        "SELECT * FROM content_badge_hand WHERE show_id = ?", (show_id,))}
    mine = {b for b, h in hand.items() if h["shown"]}
    lit = {k for k, b in found.items() if b["lights"]} | mine
    if lit & {"porn", "erotic", "nudity"}:
        lit.discard("ecchi")
    if "porn" in lit:
        lit.discard("erotic")
    if {"sad", "happy"} <= lit:
        lit -= {"sad", "happy"}  # a bit of both: no mask
    if "gore" in lit and "violence" in lit:  # one icon, the stronger; the reasons stay
        heavy = found.setdefault("gore", {"lights": ON, "reasons": {}})
        heavy["reasons"] = {**found.get("violence", {"reasons": {}})["reasons"],
                            **heavy["reasons"]}
        lit.discard("violence")
    lit = (lit | mine) - (hand.keys() - mine)
    out = []
    for key, label in BADGES.items():
        if key in lit:
            b = found.get(key) or {"lights": ON, "reasons": {}}
            h = hand.get(key)
            out.append({"key": key, "label": label, "by_hand": h is not None,
                        "validated": h is not None and bool(h["reviewed"]),
                        "pale": bool(h["pale"]) if h else b["lights"] == PALE,
                        "since": None if h else b["since"],
                        "reasons": [{**r, "sources": sorted(r["sources"])}
                                    for r in b["reasons"].values()]})
    return out


def set_by_hand(conn, show_id: str, badge: str, shown: bool | None, *, reviewed: bool = False,
                pale: bool = False) -> None:
    """None: back to what the sources say."""
    if badge not in BADGES:
        raise ValueError(f"no such badge: {badge}")
    conn.execute("DELETE FROM content_badge_hand WHERE show_id = ? AND badge = ?",
                 (show_id, badge))
    if shown is not None:
        conn.execute("INSERT INTO content_badge_hand (show_id, badge, shown, created_at, reviewed,"
                     " pale) VALUES (?, ?, ?, ?, ?, ?)",
                     (show_id, badge, int(shown), util.now_utc_iso(), int(reviewed), int(pale)))


# ── The review: every badge two weeks old becomes the user's own word ──────────


def review(conn) -> dict:
    """The titles with badges to validate, the heaviest badge first: {titles: [{id, title, type,
    status, badges: [{key, pale, ddd}]}], younger, remind}. `younger`: badges not two weeks old
    yet. `remind`: there are some, and the last review is a week ago or more."""
    old, titles, younger = util.utc_iso_offset(-REVIEW_DAYS), [], 0
    rank = {b: n for n, b in enumerate(BADGES)}
    for s in conn.execute(
            "SELECT * FROM show s WHERE tracked = 1 AND status <> 'skipped' AND (EXISTS (SELECT 1"
            " FROM content_badge b WHERE b.show_id = s.id) OR (tracking_space = 'tv' AND"
            " genres_raw LIKE '%Comedy%'))").fetchall():
        open_ = [b for b in of_show(conn, s["id"]) if not b["by_hand"]]
        due = [b for b in open_ if b["since"] <= old]
        younger += len(open_) - len(due)
        if due:
            titles.append({
                "id": s["id"], "title": list_page.title_of(s), "status": s["status"],
                "type": ("movie" if s["media_shape"] == "movie"
                         else "anime" if s["tracking_space"] == "anime" else "tv"),
                "badges": [{"key": b["key"], "pale": b["pale"],
                            "ddd": any("ddd" in r["sources"] for r in b["reasons"])}
                           for b in due]})
    titles.sort(key=lambda t: (rank[t["badges"][0]["key"]], t["title"].casefold()))
    last = conn.execute(
        "SELECT MAX(created_at) FROM content_badge_hand WHERE reviewed = 1").fetchone()[0]
    return {"titles": titles, "younger": younger, "remind": bool(titles) and (
        last is None or last <= util.utc_iso_offset(-REVIEW_EVERY))}


def validate(conn, titles: list[dict]) -> int:
    """What the user had before them: [{id, badges, wrong}]. Kept as it is from now on; a badge not
    in the list is not touched, nor one that changed hands meanwhile."""
    n = 0
    for t in titles:
        now = {b["key"]: b for b in of_show(conn, t["id"])}
        for key in t.get("badges") or []:
            if key in now and not now[key]["by_hand"]:
                set_by_hand(conn, t["id"], key, True, reviewed=True, pale=now[key]["pale"])
                n += 1
        for key in t.get("wrong") or []:
            if key in now and not now[key]["by_hand"]:
                set_by_hand(conn, t["id"], key, False, reviewed=True)
                n += 1
    return n


# ── Asking ─────────────────────────────────────────────────────────────────────

_TITLES = """
    SELECT s.id, s.media_shape = 'movie' AS movie, s.status, s.tracking_space = 'anime' AS anime,
        (SELECT external_id FROM show_external_id x WHERE x.show_id = s.id AND service = 'imdb')
            AS imdb,
        (SELECT external_id FROM show_external_id x WHERE x.show_id = s.id AND service = 'tmdb')
            AS tmdb,
        c.ref, c.checked_at
    FROM show s LEFT JOIN content_badge_check c
        ON c.show_id = s.id AND c.entry = 0 AND c.source = 'ddd'
    WHERE s.tracked = 1"""


def _ddd_due(conn) -> list:
    """Airing, to come, then the rest still to watch; anime after all the others, since AniList
    and MAL have spoken of it (user 2027-01-02). Then the finished titles never asked about, in the
    same order: once, the review keeps what they give."""
    at = util.utc_iso_offset
    rows = conn.execute(f"""
        SELECT * FROM (SELECT t.*, CASE
            WHEN t.movie AND s.release_date BETWEEN :m30 AND :p30 THEN 0
            WHEN NOT t.movie AND EXISTS (SELECT 1 FROM episode e WHERE e.show_id = t.id
                AND e.season > 0 AND e.air_date_utc BETWEEN :m14 AND :p14) THEN 0
            WHEN t.movie AND s.release_date > :now THEN 1
            WHEN NOT t.movie AND NOT EXISTS (SELECT 1 FROM episode e WHERE e.show_id = t.id
                AND e.season > 0 AND e.air_date_utc < :now) THEN 1
            ELSE 2 END AS grp, t.status NOT IN ('watching', 'planned') AS finished
            FROM ({_TITLES} AND s.status <> 'skipped') t JOIN show s ON s.id = t.id)
        WHERE (imdb IS NOT NULL OR tmdb IS NOT NULL) AND (checked_at IS NULL
            OR (NOT finished AND checked_at < CASE grp WHEN 0 THEN :airing ELSE :rest END))
        ORDER BY finished, anime, grp, checked_at IS NOT NULL, checked_at, id""", {
        "m30": at(-30)[:10], "p30": at(30)[:10], "m14": at(-14), "p14": at(14), "now": at(0),
        "airing": at(-AIRING_DAYS), "rest": at(-REST_DAYS)}).fetchall()
    return rows


def _ask_ddd(client: ddd_client.DddClient, row) -> tuple[int | None, list[Row]]:
    item = int(row["ref"]) if row["ref"] else client.find(row["imdb"], row["tmdb"], row["movie"])
    return item, from_ddd(client.topics(item)) if item else []


def _entries(conn, show_id: str | None = None) -> list:
    """(show, AniList id, MAL id) of every followed anime entry, seasons and films."""
    one, args = (" AND s.id = ?", (show_id,)) if show_id else ("", ())
    return conn.execute(
        "SELECT DISTINCT s.id AS show_id, z.anilist_id, z.mal_id FROM show s"
        " JOIN season z ON z.show_id = s.id WHERE s.tracked = 1 AND s.tracking_space = 'anime'"
        f" AND (z.anilist_id IS NOT NULL OR z.mal_id IS NOT NULL){one}"
        " UNION SELECT s.id, (SELECT CAST(external_id AS INTEGER) FROM show_external_id x"
        "   WHERE x.show_id = s.id AND service = 'anilist'),"
        "  (SELECT CAST(external_id AS INTEGER) FROM show_external_id x"
        "   WHERE x.show_id = s.id AND service = 'mal') FROM show s"
        f" WHERE s.tracked = 1 AND s.tracking_space = 'anime' AND s.media_shape = 'movie'{one}",
        args * 2).fetchall()


def airing(conn) -> set[str]:
    """The shows to watch with an episode in the two weeks before or after today: the user's first
    in every fill (2027-01-02)."""
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT s.id FROM show s JOIN episode e ON e.show_id = s.id WHERE s.tracked = 1"
        " AND s.status IN ('watching', 'planned') AND e.season > 0"
        " AND e.air_date_utc BETWEEN ? AND ?",
        (util.utc_iso_offset(-14), util.utc_iso_offset(14)))}


def _anime_due(conn, source: str) -> list[tuple[str, int]]:
    """Never asked, or still to be watched and asked four weeks ago; what airs now first."""
    column = "anilist_id" if source == "anilist" else "mal_id"
    seen = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT show_id, entry, checked_at FROM content_badge_check WHERE source = ?", (source,))}
    status = dict(conn.execute("SELECT id, status FROM show").fetchall())
    old, now = util.utc_iso_offset(-REST_DAYS), airing(conn)
    out = []
    for r in _entries(conn):
        if (entry := r[column]) is None:
            continue
        at = seen.get((r["show_id"], entry))
        if at is None or (at < old and status[r["show_id"]] in ("watching", "planned")):
            out.append((r["show_id"] not in now,
                        status[r["show_id"]] not in ("watching", "planned"), at is not None,
                        r["show_id"], entry))
    if not out:  # nothing waits: the finished ones, the longest ago first
        known = {(r["show_id"], r[column]) for r in _entries(conn)}
        half_year = util.utc_iso_offset(-OLD_DAYS)
        return [k for k, at in sorted(seen.items(), key=lambda x: x[1])
                if at < half_year and k in known][:OLD_BATCH]
    return [(s, e) for *_, s, e in sorted(out)]


def fill_steps(conn):
    """One hour's share of each source. A source that does not answer waits for the next hour."""
    cfg = config.get_current()
    drop_old(conn)
    filled = 0
    anilist = _anime_due(conn, "anilist")
    ids = list(dict.fromkeys(e for _, e in anilist))[:50]
    if ids:
        yield "AniList"
        try:
            said = anilist_client.fetch_content(ids)
            for show_id, entry in anilist:
                if entry in ids:  # one AniList does not know has no badges
                    store(conn, show_id, entry, "anilist", from_anilist(said.get(entry) or {}))
                    filled += 1
        except anilist_client.AniListError as e:
            log.warning("badges: AniList: %s", e)
    mal = _anime_due(conn, "mal") if cfg.mal_client_id else []
    for show_id, entry in mal[:MAL_BATCH]:
        yield "MAL"
        try:
            details = mal_client.fetch_content(entry, cfg.mal_client_id)
        except mal_client.MALError as e:
            log.warning("badges: MAL: %s", e)
            break
        store(conn, show_id, entry, "mal", from_mal(details or {}))
        filled += 1
    ddd = _ddd_due(conn) if cfg.doesthedogdie_api_key else []
    if ddd:
        with ddd_client.DddClient(cfg.doesthedogdie_api_key, keep=DDD_KEEP) as client:
            for row in ddd[:DDD_BATCH]:
                client.keep = DDD_KEEP_ONCE if row["finished"] else DDD_KEEP
                try:
                    item, rows = yield partial(_ask_ddd, client, row)
                except ddd_client.DddError as e:
                    log.warning("badges: Does the Dog Die: %s", e)
                    break
                store(conn, row["id"], 0, "ddd", rows, item)
                filled += 1
    films = _films_due(conn) if cfg.tmdb_api_key else []
    if films:
        with tmdb_client.TmdbClient(cfg.tmdb_api_key) as client:
            for show_id, tmdb in films[:TMDB_BATCH]:
                yield "TMDB"
                try:
                    store(conn, show_id, 0, "tmdb", from_keywords(client.movie_keywords(int(tmdb))))
                except tmdb_client.TmdbError as e:
                    log.warning("badges: TMDB: %s", e)
                    break
                filled += 1
    conn.commit()
    return {"filled": filled, "remaining": len(anilist) + len(mal) + len(ddd) + len(films)}


def _films_due(conn) -> list:
    """Films never asked about, and those asked before they were a month old."""
    return conn.execute(
        "SELECT s.id, x.external_id FROM show s JOIN show_external_id x ON x.show_id = s.id"
        " AND x.service = 'tmdb' LEFT JOIN content_badge_check c ON c.show_id = s.id"
        " AND c.source = 'tmdb' WHERE s.tracked = 1 AND s.media_shape = 'movie'"
        " AND s.status <> 'skipped' AND (c.checked_at IS NULL OR (c.checked_at < ?"
        " AND s.release_date > substr(c.checked_at, 1, 10)))"
        " ORDER BY c.checked_at IS NOT NULL, s.status = 'completed', s.id",
        (util.utc_iso_offset(-REST_DAYS),)).fetchall()


# ── One title: its page is opened, or its refresh button pressed ───────────────


def wanted(conn, show_id: str, hours: float | None = None) -> dict | None:
    """What to ask about one show, or None when all is known. `hours`: the refresh button, which
    asks again what is older than that."""
    def old(at, days):
        return at is None or at < util.utc_iso_offset(-(hours / 24 if hours else days))

    cfg = config.get_current()
    seen = {(r["source"], r["entry"]): r["checked_at"] for r in conn.execute(
        "SELECT * FROM content_badge_check WHERE show_id = ?", (show_id,))}
    title = conn.execute(_TITLES + " AND s.id = ?", (show_id,)).fetchone()
    want: dict = {}
    if title and cfg.doesthedogdie_api_key and (title["imdb"] or title["tmdb"]) and old(
            seen.get(("ddd", 0)), ONCE_MORE_DAYS):
        want["ddd"] = dict(title)
    always = 10 ** 5  # asked once; again only by the button
    for r in _entries(conn, show_id):
        for source, entry in (("anilist", r["anilist_id"]), ("mal", r["mal_id"])):
            if entry and old(seen.get((source, entry)), always) and (
                    source == "anilist" or cfg.mal_client_id):
                want.setdefault(source, []).append(entry)
    return want or None


def ask(want: dict, *, button: bool = False) -> list[tuple]:
    """The network half of a look-up: no database, so it can run in a thread. → store() calls."""
    cfg, out = config.get_current(), []
    if "ddd" in want:
        key = (button and cfg.doesthedogdie_refresh_api_key) or cfg.doesthedogdie_api_key
        try:
            with ddd_client.DddClient(key) as client:
                item, rows = _ask_ddd(client, want["ddd"])
            out.append((0, "ddd", rows, item))
        except ddd_client.DddError as e:
            log.warning("badges: Does the Dog Die: %s", e)
    try:
        if want.get("anilist"):
            said = anilist_client.fetch_content(want["anilist"])
            out += [(e, "anilist", from_anilist(said.get(e) or {})) for e in want["anilist"]]
        for entry in want.get("mal", [])[:12]:
            out.append((entry, "mal", from_mal(
                mal_client.fetch_content(entry, cfg.mal_client_id) or {})))
    except (anilist_client.AniListError, mal_client.MALError) as e:
        log.warning("badges: %s", e)
    return out


# ── The Bechdel test: one list from Wikidata, once in four weeks ───────────────

_BECHDEL = """SELECT ?imdb WHERE { ?i p:P5021 ?s . ?s ps:P5021 wd:Q4165246 ;
 pq:P9259 wd:Q105773168 . ?i wdt:P345 ?imdb }"""
_bechdel_asked = 0.0


def bechdel_due(conn) -> bool:
    row = conn.execute("SELECT MAX(checked_at) FROM content_badge_check"
                       " WHERE source = 'wikidata'").fetchone()
    return (not row[0] or row[0] < util.utc_iso_offset(-REST_DAYS)) and (
        time.time() - _bechdel_asked > 86400)


def fetch_bechdel() -> set[str]:
    """The IMDb ids of the titles that pass."""
    global _bechdel_asked
    _bechdel_asked = time.time()
    r = httpx.get("https://query.wikidata.org/sparql", timeout=60.0,
                  params={"query": _BECHDEL, "format": "json"},
                  headers={"User-Agent": "media-library/1.0"})
    r.raise_for_status()
    return {b["imdb"]["value"] for b in r.json()["results"]["bindings"]}


def store_bechdel(conn, passing: set[str]) -> int:
    if not passing:
        return 0
    had = {r[0] for r in conn.execute(
        "SELECT show_id FROM content_badge WHERE source = 'wikidata'")}
    n = 0
    for show_id, imdb in conn.execute(
            "SELECT s.id, x.external_id FROM show s JOIN show_external_id x ON x.show_id = s.id"
            " AND x.service = 'imdb' WHERE s.tracked = 1").fetchall():
        if imdb in passing:
            store(conn, show_id, 0, "wikidata", [("bechdel", "passes the Bechdel test", None, ON)])
            had.discard(show_id)
            n += 1
    for show_id in had:  # no longer on the list
        for table in ("content_badge", "content_badge_check"):
            conn.execute(f"DELETE FROM {table} WHERE source = 'wikidata' AND show_id = ?",
                         (show_id,))
    conn.commit()
    return n
