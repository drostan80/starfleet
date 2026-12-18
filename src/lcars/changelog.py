"""The running version and the changelog shown on the settings page (user 2026-12-18).

The version is the image tag CI builds the image with (`APP_VERSION` build arg -> the
`LCARS_VERSION` env var); a development run has none and reports "dev". The changelog is
`CHANGELOG.md`, newest release first, written by hand for every release:

    ## v0.4.48 — 2026-12-18
    - Plain-language line per change.

`load` turns it into [{"version", "date", "items": [...]}, ...]."""

import os
import re
from pathlib import Path

_HEADING = re.compile(r"^##\s+v?(?P<version>\S+)(?:\s+[—–-]\s+(?P<date>\S+))?\s*$")


def app_version() -> str:
    return os.environ.get("LCARS_VERSION", "").strip() or "dev"


def _path() -> Path | None:
    for candidate in (Path(os.environ.get("LCARS_CHANGELOG", "")),
                      Path.cwd() / "CHANGELOG.md",
                      Path(__file__).resolve().parents[2] / "CHANGELOG.md"):
        if candidate.is_file():
            return candidate
    return None


def parse(text: str) -> list[dict]:
    releases: list[dict] = []
    for line in text.splitlines():
        m = _HEADING.match(line.strip())
        if m:
            releases.append({"version": m["version"], "date": m["date"], "items": []})
        elif releases and line.lstrip().startswith(("- ", "* ")):
            releases[-1]["items"].append(line.lstrip()[2:].strip())
    return releases


def load() -> list[dict]:
    path = _path()
    return parse(path.read_text(encoding="utf-8")) if path else []
