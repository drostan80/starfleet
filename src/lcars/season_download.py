"""The "Download season" button (user, 2026-12-27) — RULEBOOK R2.12a, R5.6a.

Everywhere else Sonarr is asked for future episodes only. This is the one place where you ask for a
whole TVDB season: its aired episodes without a file are monitored and searched, the coming ones
monitored. Specials and films have no such button.

A show Sonarr does not have is added only when you said so (R5.9: adding is manual). Sonarr reads a
new show's episodes first, and applies its own monitoring choice when it is done; the season is set
after that, never before.

Everything here talks to Sonarr only, and runs in a thread: the site keeps answering meanwhile. The
database part (status, link, tags) is the caller's (resolvers.downloadSeason).
"""

from __future__ import annotations

import time

from lcars import arr_profile, sonarr_client, util

READ_SECONDS = 90.0  # how long a newly added show may take to list its episodes


class DownloadError(ValueError):
    """The season cannot be downloaded (the message says why)."""


def _split(episodes: list[dict], number: int) -> tuple[list[dict], list[dict], list[dict]]:
    """The season's episodes: (aired without a file, with a file, still to come)."""
    now = util.now_utc_iso()
    missing, here, coming = [], [], []
    for e in episodes:
        if e.get("seasonNumber") != number:
            continue
        if e.get("hasFile"):
            here.append(e)
        elif e.get("airDateUtc") and e["airDateUtc"] <= now:
            missing.append(e)
        else:
            coming.append(e)
    return missing, here, coming


def look(cfg, tvdb_id: int, number: int) -> dict | None:
    """What Sonarr has of the season: {missing, here, coming}; None when it lacks the show."""
    with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key) as client:
        series = client.series_by_tvdb_id(tvdb_id)
        if series is None:
            return None
        parts = _split(client.episodes(series["id"]), number)
    return dict(zip(("missing", "here", "coming"), map(len, parts), strict=True))


def _add(client, cfg, tvdb_id: int, anime: bool) -> dict:
    """The show in Sonarr with nothing monitored, once Sonarr has read its episodes."""
    folder = cfg.sonarr_anime_root_folder if anime else cfg.sonarr_tv_root_folder
    try:
        profile = arr_profile.profile_id(
            client, cfg.sonarr_anime_quality_profile if anime else cfg.sonarr_tv_quality_profile,
            cfg.sonarr_anime_quality_profile_id if anime else cfg.sonarr_tv_quality_profile_id,
            "Sonarr")
    except arr_profile.ProfileError as e:
        raise DownloadError(str(e)) from e
    if not (folder and profile):
        raise DownloadError("LCARS has no Sonarr folder or quality set for new shows")
    found = [c for c in client.lookup_series(f"tvdb:{tvdb_id}") if c.get("tvdbId") == tvdb_id]
    if not found:
        raise DownloadError(f"Sonarr finds no show with the TVDB id {tvdb_id}")
    c = found[0]
    series = client.add_series({
        "title": c["title"], "tvdbId": tvdb_id, "qualityProfileId": profile,
        "titleSlug": c.get("titleSlug"), "images": c.get("images", []),
        "seasons": c.get("seasons", []), "rootFolderPath": folder, "monitored": True,
        "seasonFolder": True,
        "addOptions": {"monitor": "none", "searchForMissingEpisodes": False},
    })
    if series.get("id") is None:  # external writes are captured: nothing was added
        return series
    deadline = time.monotonic() + READ_SECONDS
    while time.monotonic() < deadline:
        time.sleep(1.0)
        # `addOptions` goes away once Sonarr has applied them; before that it would undo ours
        now = client.series(series["id"])
        if not now.get("addOptions") and client.episodes(series["id"]):
            return now
    raise DownloadError(
        "the show is in Sonarr now, but Sonarr is still reading its episodes:"
        " try again in a minute")


def run(
    cfg, tvdb_id: int, number: int, *, anime: bool, add: bool, follow: set[int] = frozenset(),
) -> dict:
    """Monitors the season and searches what is missing. `follow`: the seasons you follow, whose
    coming episodes a newly added show monitors too (R5.5).
    Returns {added, slug, missing, here, coming}."""
    with sonarr_client.SonarrClient(cfg.sonarr_url, cfg.sonarr_api_key, timeout=30.0) as client:
        series = client.series_by_tvdb_id(tvdb_id)
        added = series is None
        if added:
            if not add:
                raise DownloadError("this show is not in Sonarr")
            series = _add(client, cfg, tvdb_id, anime)
        done = {"added": added, "slug": series.get("titleSlug"),
                "missing": 0, "here": 0, "coming": 0}
        if series.get("id") is None:
            return done
        episodes = client.episodes(series["id"])
        missing, here, coming = _split(episodes, number)
        if not (missing or here or coming):
            raise DownloadError(f"Sonarr has no season {number} of this show")
        wanted = {number} | (set(follow) if added else set())
        series["monitored"] = True
        for entry in series.get("seasons", []):
            if entry.get("seasonNumber") in wanted:
                entry["monitored"] = True
        client.update_series(series)
        ids, aired = [e["id"] for e in missing + coming], []
        for n in wanted - {number}:  # Sonarr monitors a whole season with its flag: coming only
            old, _, ahead = _split(episodes, n)
            ids += [e["id"] for e in ahead]
            aired += [e["id"] for e in old]
        if ids:
            client.monitor_episodes(ids, True)
        if aired:
            client.monitor_episodes(aired, False)
        if missing and here:  # some are here: only the others are searched
            client.search_episodes([e["id"] for e in missing])
        elif missing:
            client.search_season(series["id"], number)
    return {**done, "missing": len(missing), "here": len(here), "coming": len(coming)}
