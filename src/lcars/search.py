"""The `/` search: titles and other names first, best match first, then synopses.

Letters only: case, accents and punctuation do not count, on either side ("pokemon" finds
Pokémon, "re zero" and "rezero" find Re:ZERO), like the List page's own filter.
"""

from __future__ import annotations

import re
import unicodedata

_TITLES = ("display_title_override", "title_english", "title_romaji", "title_native")
_NOT_LETTERS = re.compile(r"[\W_]+")


def plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return _NOT_LETTERS.sub(" ", text).strip()


def _rank(name: str, wanted: str, words: list[str]) -> int | None:
    """0 is that very name; None is no match."""
    if name == wanted:
        return 0
    if name.startswith(wanted + " "):
        return 1
    if name.startswith(wanted):
        return 2
    if f" {wanted} " in f" {name} ":
        return 3
    if all(w in name for w in words):
        return 4
    return 5 if wanted.replace(" ", "") in name.replace(" ", "") else None


def shows(conn, query: str) -> list[dict]:
    wanted = plain(query)
    if not wanted:
        return []
    words = wanted.split()
    other: dict[str, list[str]] = {}
    for show_id, synonym in conn.execute("SELECT show_id, synonym FROM show_synonym"):
        other.setdefault(show_id, []).append(synonym)
    found = []
    for row in conn.execute("SELECT rowid, * FROM show"):
        names = [row[t] for t in _TITLES if row[t]]
        ranks = [r for n in names if (r := _rank(plain(n), wanted, words)) is not None]
        ranks += [r + 0.5 for n in other.get(row["id"], ())
                  if (r := _rank(plain(n), wanted, words)) is not None]
        if ranks:
            best = min(ranks)
        elif row["synopsis"] and f" {wanted}" in f" {plain(row['synopsis'])}":
            best = 9
        else:
            continue
        title = plain(row["display_title_override"] or row[f"title_{row['primary_title']}"] or "")
        found.append(((best, not row["tracked"], len(title), title), dict(row)))
    found.sort(key=lambda f: f[0])
    return [show for _, show in found]
