"""Does the Dog Die, API v3 (https://api.doesthedogdie.com/api/3.0): community votes on what is in a
film or series. Free tier: non-commercial, 30 requests a minute and 5,000 a month for the account,
whatever the number of keys. Their terms: nothing kept over 30 days, no bulk download, and "Powered
by DoesTheDogDie.com", linked, on every view that shows their data.
"""

import httpx

URL = "https://www.doesthedogdie.com/api/v3"
MINUTE_LEFT = 3  # stop before the last ones of the minute


class DddError(Exception):
    pass


class DddClient:
    def __init__(self, key: str, *, keep: int = 0, transport: httpx.BaseTransport | None = None):
        """`keep`: requests of the month to leave for others; then it stops by itself."""
        self._http = httpx.Client(timeout=15.0, headers={"X-API-KEY": key}, transport=transport)
        self.keep = keep
        self.done = False  # no more requests now

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._http.close()

    def _get(self, path: str, **params):
        if self.done:
            raise DddError("no requests left for now")
        try:
            r = self._http.get(URL + path, params=params)
        except httpx.HTTPError as e:
            raise DddError(f"no answer: {e}") from e
        left = r.headers.get("x-ratelimit-remaining-month", "")
        minute = r.headers.get("x-ratelimit-remaining-minute", "")
        self.done = (r.status_code == 429 or (left.isdigit() and int(left) <= self.keep)
                     or (minute.isdigit() and int(minute) < MINUTE_LEFT))
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise DddError(f"HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise DddError("unreadable answer") from e

    def find(self, imdb: str | None, tmdb: str | None, movie: bool) -> int | None:
        """Their id of a title; None when they do not have it."""
        if imdb:
            return next((i["id"] for i in self._get("/items", imdb=imdb) or []
                         if i.get("imdbId") == imdb), None)
        kind = "Movie" if movie else "TV Show"  # a TMDB id alone may be a film's or a series'
        return next((i["id"] for i in self._get("/items", tmdb=tmdb) or []
                     if str(i.get("tmdbId")) == str(tmdb) and i.get("itemTypeName") == kind), None)

    def topics(self, item: int) -> dict[int, dict]:
        """{topic id: {yes, no, level}} of the whole title. A series has a row per season and
        episode too, unlabelled: the one with the most votes is the whole series' (5,643 of the
        5,717 compared on 2027-01-02)."""
        out: dict[int, dict] = {}
        for t in (self._get(f"/items/{item}") or {}).get("topicItemStats") or []:
            yes, no = t.get("yesSum") or 0, t.get("noSum") or 0
            old = out.get(t["topicId"])
            if old is None or yes + no > old["yes"] + old["no"]:
                out[t["topicId"]] = {"yes": yes, "no": no, "level": _level(t.get("severity"))}
        return out


def _level(severity: dict | None) -> str | None:
    """The word most members chose, once three have."""
    counts = (severity or {}).get("counts") or []
    if sum(counts) < 3:
        return None
    return severity["levels"][counts.index(max(counts))]
