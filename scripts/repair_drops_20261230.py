#!/usr/bin/env python3
"""One-time, 2026-12-30 (user's list): shows dropped at some point that LCARS left planned.

Through the server's own API, so the rules, the lists and Sonarr follow as for a click. Needs
v0.4.68 (R2.13d, and a season in parts that stays skipped). Take a labelled snapshot first.
    python3 repair_drops_20261230.py URL TOKEN [--go]      without --go: only says what it would do
"""

import json
import sys
import urllib.error
import urllib.request

DROPPED = """My Hero Academia|Turkey! Time to Strike|Disney Twisted-Wonderland: The Animation
A Shop for Killers|Cross|Attack on Titan|Bungo Stray Dogs|Bye Bye, Earth|Captain Tsubasa
Dr. Slump: Arale-chan|Dragon Ball|Dragon Ball Z|Durarara!!|Fairy Princess Minky Momo
Fist of the North Star|Freezing|How NOT to Summon a Demon Lord|Hozuki's Coolheadedness
Is the Order a Rabbit?|K-ON!|Last Exile|Love, Chunibyo & Other Delusions|Maison Ikkoku
My Teen Romantic Comedy SNAFU|Oh! My Goddess (TV)|PSYCHO-PASS|Ranma ½|Record of Lodoss War
Sailor Moon|Saint Seiya: Knights of the Zodiac|Tokyo Ghoul|T・P BON|Wagnaria!!
Yakitate!! Japan""".replace("\n", "|").split("|")
COMPLETED = "High School DxD"  # every season; its OVAs and specials skipped

url, token = sys.argv[1:3]
go = "--go" in sys.argv


def ask(query, **variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    r = urllib.request.Request(url, body, {
        "Content-Type": "application/json", "Authorization": f"Bearer {token}",
        "X-LCARS-Client": "claude-code"})
    try:
        said = json.loads(urllib.request.urlopen(r, timeout=120).read())
    except urllib.error.HTTPError as e:
        said = json.loads(e.read())
    if said.get("errors"):
        raise RuntimeError(said["errors"][0]["message"])
    return said["data"]


WATCHES = """query($id: ID!) { show(id: $id) { episodes(first: 500) { edges { node { season
  watchEvents(first: 5) { edges { node { id } } } } } } } }"""


def special_watches(sid):
    return {w["node"]["id"] for e in ask(WATCHES, id=sid)["show"]["episodes"]["edges"]
            if e["node"]["season"] == 0 for w in e["node"]["watchEvents"]["edges"]}


LOOK = """query($id: ID!) { show(id: $id) { displayTitle status levels(first: 200) { edges { node {
  id kind seasonNumber partNumber label status } } } } }"""


def look(sid):
    s = ask(LOOK, id=sid)["show"]
    levels = [e["node"] for e in s["levels"]["edges"]]
    return s["status"], levels


def line(status, levels):
    seasons = sorted((x["seasonNumber"], x["status"]) for x in levels
                     if x["kind"] == "tvdb_season" and x["seasonNumber"])
    left = sum(x["status"] in ("PLANNED", "WATCHING", None) for x in levels)
    return f"{status} " + " ".join(f"S{n}:{st.lower()}" for n, st in seasons) + f" (open: {left})"


found, after = {}, None
while True:
    page = ask("query($a: String) { shows(first: 500, after: $a) { edges { node { id displayTitle"
               " titleEnglish titleRomaji tracked } } pageInfo { hasNextPage endCursor } } }",
               a=after)["shows"]
    for e in page["edges"]:
        n = e["node"]
        if n["tracked"]:
            found.setdefault(n["titleEnglish"] or n["titleRomaji"], []).append(n["id"])
    if not page["pageInfo"]["hasNextPage"]:
        break
    after = page["pageInfo"]["endCursor"]

bad = [t for t in [*DROPPED, COMPLETED] if len(found.get(t, [])) != 1]
if bad:
    sys.exit(f"not exactly one show: {bad}")
for title in DROPPED:
    sid = found[title][0]
    before = line(*look(sid))
    if go:
        ask("mutation($s: ID!) { setStatus(showId: $s, status: DROPPED, confirmed: true) { id } }",
            s=sid)
    print(f"{title}: {before}" + (f"  ->  {line(*look(sid))}" if go else ""))
sid = found[COMPLETED][0]
status, levels = look(sid)
before = line(status, levels)
if go:
    seen = special_watches(sid)
    for x in levels:
        if x["kind"] == "tvdb_season" and x["seasonNumber"] and x["status"] != "COMPLETED":
            ask("mutation($z: ID!) { setSeasonStatus(seasonId: $z, status: COMPLETED,"
                " confirmed: true) { id } }", z=x["id"])
        elif x["kind"] == "special" and x["status"] in ("PLANNED", "WATCHING", None):
            ask("mutation($z: ID!) { setSeasonStatus(seasonId: $z, status: SKIPPED,"
                " confirmed: true) { id } }", z=x["id"])
    for w in special_watches(sid) - seen:  # a special inside a completed season: not watched
        ask("mutation($w: ID!) { deleteWatchEvent(watchEventId: $w) }", w=w)
print(f"{COMPLETED}: {before}" + (f"  ->  {line(*look(sid))}" if go else ""))
