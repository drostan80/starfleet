"""fanart.tv v3.2 — banners and backgrounds (series by TVDB id, movies by TMDB/IMDb id).

A show fanart.tv doesn't know answers 404: that is "no art", not an error.
`season` numbers follow TVDB ("1", "01", "all" = the whole show).
"""

import time

import httpx

BASE_URL = "https://webservice.fanart.tv/v3.2"
_PACE_SECONDS = 0.35
_last_call = 0.0

_SERIES_KEYS = {"tvbanner": "banner", "seasonbanner": "banner",
                "showbackground": "background", "show4kbackground": "background"}
_MOVIE_KEYS = {"moviebanner": "banner", "moviebackground": "background",
               "movie4kbackground": "background"}
# added to the likes so that English / textless art always ranks above other languages
_PREFERRED_LANGUAGE_BONUS = 100000


class FanartError(Exception):
    pass


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse(data: dict, movie: bool) -> list[dict]:
    """`{kind, url, width, height, language, source_score, season_number}` per image."""
    results = []
    for key, kind in (_MOVIE_KEYS if movie else _SERIES_KEYS).items():
        for img in data.get(key) or []:
            url = img.get("url")
            if not url:
                continue
            season = None
            if key == "seasonbanner" and img.get("season") != "all":
                season = _int(img.get("season"))
                if not season:  # specials ("0") or unreadable: no season to put it on
                    continue
            lang = img.get("lang") or ""
            lang = None if lang in ("", "00") else lang
            score = _int(img.get("likes")) or 0
            if lang in (None, "en"):
                score += _PREFERRED_LANGUAGE_BONUS
            results.append({
                "kind": kind, "url": url, "width": _int(img.get("width")),
                "height": _int(img.get("height")), "language": lang,
                "source_score": score, "season_number": season,
            })
    return results


def fetch(api_key: str, external_id: str, *, movie: bool,
          client: httpx.Client | None = None) -> list[dict]:
    global _last_call
    wait = _PACE_SECONDS - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()
    path = f"{BASE_URL}/{'movies' if movie else 'tv'}/{external_id}"
    try:
        # the key goes in a header so it never appears in a logged URL
        response = (client or httpx).get(path, headers={"api-key": api_key}, timeout=15.0)
    except httpx.HTTPError as e:
        raise FanartError(f"fanart.tv unreachable: {type(e).__name__}") from e
    if response.status_code == 404:
        return []
    if response.status_code != 200:
        raise FanartError(f"fanart.tv answered {response.status_code}")
    try:
        return parse(response.json(), movie)
    except ValueError as e:
        raise FanartError("fanart.tv sent an unreadable answer") from e
