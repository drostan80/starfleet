# Changelog

Newest first. One plain-language line per change; written by hand for every release and shown on the
Settings page (parsed by `src/lcars/changelog.py`: a `## vX.Y.Z — date` heading, then `- ` lines).

## v0.4.49 — 2026-12-23
- Six dark designs: Slab (the new default), Midnight (the original look), Glass, Modern, LCARS and Cinema. The
  round button at the bottom right switches the design on the device you are on.
- New Default Design setting on the Settings page, kept on the server: every device follows it unless it picked
  its own design with the button.
- Starfleet is now always dark, even on a device set to light mode.

## v0.4.48 — 2026-12-18
- Settings page now shows the version that is live and this changelog.
- A cour (part) of a season that has no episode range now gets one automatically each night, so its
  watched episodes reach AniList and MAL (one such part on prod: Haruhi Suzumiya S1).
- New rule check R1.11c lists episodes of a split season that no part holds.

## v0.4.47 — 2026-12-18
- New banner source priority order: TheTVDB, then AniList, then TVmaze, then fanart.tv. It applies to empty
  banner slots only; a banner already showing is never replaced.
- Fixed: a skipped mini-season (or special) could unmonitor its main season in Sonarr (it hit The Apothecary
  Diaries). Only a TVDB season and its parts now touch Sonarr, and a part stops its season only when every
  part is stopped.
- Completed shows that Sonarr still lists as continuing are refreshed weekly, so a new season is found and the
  show goes back to planned.

## v0.4.46 — 2026-12-17
- Added fanart.tv as a banner and background source, for shows and for seasons.
- A real banner now wins over a background.
- Art is re-checked on a schedule (open shows every 3 days), and shows without a banner are backfilled.
