"""lcars.ini + env var loading — SCOPE.md §11.2/§8.

Mirrors aniq's own config.py pattern (file < env precedence, same
configparser-based shape) rather than inventing a new one — see
CLAUDE.md's own note in the Data fork for why that pattern was kept.

Sonarr/Radarr credentials added here 2026-08-08 (A.8) — LCARS itself
now makes the on-demand metadata fetch (poster/synopsis/cast/episode
list/external ids) on show creation, per the user's explicit
direction: "ultimately all compute and fetch will be handled on the
server by lcars, so might as well built it this way now" — a deliberate
reversal of A.4/A.7's original "client fetches, LCARS just reconciles"
framing once it became clear that framing was only ever a Data-shaped
transitional stage, not the end state. A.8's own Media-by-id fetch is
AniList's public, unauthenticated GraphQL endpoint — no credential
needed there.

AniList OAuth credentials added here 2026-08-08 (A.9) — confirmed
directly: score/status push (§6.1/§6.8) is explicitly not the same
exception as episode watch-status (§6.8's narrow Data-only path); it
goes through LCARS, LCARS pushes it. `anilist_client_id`/`_secret`
reuse Data/aniq's existing registered AniList app (confirmed, not a
new one) — LCARS runs its own separate authorization (`lcars
anilist-login`, cli.py) to mint its own independent
`anilist_access_token`, stored the same plaintext-`lcars.ini`-chmod-600
way as everything else here (§8's own precedent, not a new pattern).
`home_timezone` added here 2026-08-08 (A.16) — §11.2 already lists it
alongside bearer_token/Sonarr/Radarr/AniList credentials as an
`lcars.ini` value, not a database row or GraphQL-mutable setting
(nothing in schema.graphql anticipated a "settings" type at all, so
this genuinely had no other candidate home — checked before assuming).
Its actual consumers (§6.13: "today" on the calendar, paced/catch-up
mode's cadence *reset*, the daily metadata-refresh cadence) are all
still-unbuilt Phase B/client concerns — A.10's own `pacedNextDate`
already built the *adaptive computation* §6.2 describes, which is pure
UTC timestamp arithmetic with no day-boundary bucketing in its own
text; A.16's job is the setting itself, per its own BUILD_PLAN text,
not retrofitting a consumer that doesn't exist yet. No validation of
the value (e.g. against `zoneinfo`) — no other value in this file is
validated either, consistent with the pattern already established
here.

MAL OAuth credentials added here 2026-08-10 (B.10) — same shape as
AniList's own (A.9), but `mal_client_secret` is genuinely optional
end-to-end, not just optional in this dataclass: MAL's own app
registration issued no secret at all for the "Other" (PKCE public
client) app type LCARS registered as, confirmed live, not assumed
(`mal_client.py`'s own module docstring has the correction against
SCOPE.md §6.9's original assumption). `mal_refresh_token` is new
relative to AniList's shape — AniList's access token doesn't expire in
any way this codebase handles, MAL's does (1 hour) with a genuinely
short-lived (1 month) refresh token behind it, so both halves of the
pair are persisted (`save_mal_tokens()` below) and refreshed
proactively (B.10's own `refreshMalTokenIfDue`, resolvers.py).
`mal_token_refreshed_at` is the due-gate for that job — same "small
last-checked timestamp, no new DB table" shape as everything else
proactively refreshed on a schedule elsewhere in this codebase, kept
in `lcars.ini` alongside the tokens themselves (not a DB row) since
it's a single global credential's own bookkeeping, not per-show/
per-season state.
"""

import configparser
import os
from dataclasses import dataclass
from pathlib import Path

from lcars import util

# Nested under a shared "starfleet" namespace, not a bare "lcars" — same
# collision-avoidance reasoning as Data's own runtime-state isolation
# (SCOPE.md §4.0 addendum): a generic top-level name risks colliding with
# some unrelated future tool using the same name.
CONFIG_PATH = Path.home() / ".config" / "starfleet" / "lcars" / "lcars.ini"

# lcars.db's default location, relative to cwd — matches alembic.ini's own
# `sqlite:///lcars.db` (§11.2) so migrations and the running app agree on
# the same file without duplicating the path in two places.
DEFAULT_DB_PATH = Path("lcars.db")


@dataclass
class Config:
    # The credential LCARS checks incoming requests against — plaintext in
    # lcars.ini, chmod 600, resolved 2026-08-08 during A.3 (SCOPE.md §8):
    # the desktop keyring pattern aniq/Data use doesn't apply to a headless
    # Docker server.
    bearer_token: str | None = None
    db_path: Path = DEFAULT_DB_PATH
    # A.8 — both optional: media_shape/tracking_space determine whether
    # either is even relevant to a given show (§5.1's file_source axis),
    # and within Phase A a show can be tracked with neither linked at all
    # (Sonarr/Radarr are "if linked", never mandatory — only AniList is,
    # for tracking_space = anime).
    sonarr_url: str | None = None
    sonarr_api_key: str | None = None
    # Jellyfin (2026-10-10): LCARS marks what you watched as played for this user — see
    # jellyfin_sync.py. `jellyfin_user` is the user's name (or id) in Jellyfin. Not configured
    # means no Jellyfin sync, the same as an unlinked service anywhere else.
    jellyfin_url: str | None = None
    jellyfin_api_key: str | None = None
    jellyfin_user: str | None = None
    # The address a browser opens for the Jellyfin links (defaults to jellyfin_url, which is what
    # LCARS itself calls). The web UI swaps the host for the one it was loaded from, like Sonarr's.
    jellyfin_public_url: str | None = None
    # "on" lets the hourly arr reconcile run the Jellyfin sync by itself; anything else leaves it to
    # the explicit `syncJellyfinWatched` mutation (the dry run, one show, the catch-up).
    jellyfin_sync: str | None = None
    # Plays in Jellyfin at or after this moment (ISO, UTC) become LCARS watches (jellyfin_sync.py,
    # phase 2). Unset means nothing is imported; older plays are only counted.
    jellyfin_import_since: str | None = None
    radarr_url: str | None = None
    radarr_api_key: str | None = None
    # 2026-08-18 — a real bug caught live: sonarr_url/radarr_url above are
    # LCARS's own outbound-API addresses (this deployment's own docker
    # network hostnames, e.g. http://sonarr:8989 — reachable from inside
    # the compose network LCARS itself runs in, nowhere else). The
    # deep-link/add-link URLs shows.py/resolvers.py hand to a *browser*
    # (write_arr_external_id, _synthetic_arr_add_edge) need a genuinely
    # browser-reachable address instead — shipped once already pointing
    # a real user's real browser at an internal hostname that can never
    # resolve for them. Deliberately a separate, optional value rather
    # than derived from sonarr_url/radarr_url: not configured means those
    # two functions skip writing/synthesizing a link at all (same
    # "not configured = same as not linked" treatment every other
    # optional integration here already gets) rather than ever falling
    # back to guessing the internal address is fine for a browser too.
    sonarr_public_url: str | None = None
    radarr_public_url: str | None = None
    # B.21 — LCARS-configured defaults for addShowWithArr's own
    # search-and-add flow: "for now" caller-supplied root folder/quality
    # profile picking was rejected in favor of these fixed values (user's
    # own call) — a true thin client shouldn't need Sonarr/Radarr-shaped
    # domain knowledge just to add a show. Not secrets (a path and an
    # integer id, not credentials) — same plain env-var-override
    # treatment sonarr_url gets, not _resolve_secret's file/_FILE
    # machinery. Split anime vs. tv for Sonarr, matching the real,
    # live-confirmed root-folder/quality-profile split already on this
    # deployment's own Sonarr instance (/data/media/anime vs
    # /data/media/Series, a distinct "[Anime] Remux-1080p" profile) — the
    # same split Data's own now-retired _pick_sonarr_defaults() heuristic
    # discovered at runtime, now a fixed value instead of a per-add pick.
    # One pair for Radarr (v1 scope — this deployment's own Radarr only
    # has one root folder today; a second anime-movie-specific pair is
    # one more field + one branch if that's ever needed). All optional:
    # not configured means the arr-add half of addShowWithArr is skipped
    # (same "not configured = same as not linked" treatment sonarr_url/
    # radarr_url already get), never a hard failure.
    sonarr_anime_root_folder: str | None = None
    sonarr_tv_root_folder: str | None = None
    # by name (arr_profile.py); an _id is the old way
    sonarr_anime_quality_profile: str | None = None
    sonarr_anime_quality_profile_id: int | None = None
    sonarr_tv_quality_profile: str | None = None
    sonarr_tv_quality_profile_id: int | None = None
    radarr_root_folder: str | None = None
    radarr_quality_profile: str | None = None
    radarr_quality_profile_id: int | None = None
    # A.9 — client_id/secret are Data/aniq's existing registered AniList
    # app's credentials (reused, confirmed, not a new registration);
    # access_token is LCARS's own, obtained via `lcars anilist-login`
    # (cli.py) and saved with save_anilist_token() below. All three
    # optional: the score/status push is best-effort (metadata.py's own
    # A.8 precedent) — not yet authenticated just means the push is
    # skipped, same as Sonarr/Radarr "not configured" above.
    anilist_client_id: str | None = None
    anilist_client_secret: str | None = None
    anilist_access_token: str | None = None
    # A.16, §6.13 — an IANA timezone name. Used to bucket UTC-stored
    # timestamps into calendar days wherever a "day" boundary matters
    # (calendar/pacing-reset/daily-refresh, §6.13); storage itself always
    # stays UTC, this never affects how a timestamp is written.
    home_timezone: str = "Europe/Dublin"
    # A.19 — fixes the show.duration_minutes gap flagged during A.13
    # (§6.6): a plain v3 TMDB API key (read-only public metadata, no
    # OAuth), covering every non-anime show (movie or TV) — AniList
    # already covers tracking_space=anime via its own `duration` field.
    # Optional, same "not configured = same as not linked, no failure to
    # report" treatment metadata.py already gives Sonarr/Radarr.
    tmdb_api_key: str | None = None
    # Art asset fetch — TVDB v4 API key for artwork retrieval (posters,
    # banners, backgrounds). JWT auth: a login call mints a ~1-month
    # token; the client caches it and refreshes on 401.
    tvdb_api_key: str | None = None
    # fanart.tv — banners and backgrounds (fanart_client.py); optional.
    fanart_api_key: str | None = None
    # Does the Dog Die (ddd_client.py): the hourly fill and pages opened; the refresh button's own.
    # One allowance for both, whatever the key.
    doesthedogdie_api_key: str | None = None
    doesthedogdie_refresh_api_key: str | None = None
    # B.10 — mal_client_secret is genuinely optional even once configured
    # (module docstring above); mal_access_token/mal_refresh_token are
    # LCARS's own, minted via `lcars mal-login` (cli.py) and kept fresh by
    # refreshMalTokenIfDue (resolvers.py). mal_token_refreshed_at gates
    # that job — a plain ISO timestamp, not validated/parsed here.
    # RULEBOOK R4.7 (phase 5.4): entries on your AniList/MAL lists that LCARS
    # doesn't track are added through the add check. Off until the phase 9
    # dry run shows you the list first.
    list_adds_enabled: bool = False
    # R4.10 (7.5): whether a change made on AniList/MAL is taken into LCARS. Off until the
    # whole new setup is live (the rebuilt LCARS already holds the correct values).
    list_intake_enabled: bool = False
    # PLAN-CODE 9.0: `capture` records every AniList/MAL/Sonarr/Radarr write
    # (and blocks the MAL token refresh) instead of sending it; `send` sends.
    # Capture unless `send` is set explicitly (external_writes.py).
    external_writes: str = "capture"
    # What happens when TheTVDB deletes and re-creates a tracked show (tvdb_replace.py): `review`
    # (default) opens a review and changes nothing until you choose; `auto` also applies a
    # replacement that the IMDb/TMDB ids, title and year all agree on; `off` doesn't look.
    tvdb_replace: str = "review"
    mal_client_id: str | None = None
    mal_client_secret: str | None = None
    mal_access_token: str | None = None
    mal_refresh_token: str | None = None
    mal_token_refreshed_at: str | None = None
    # B.5.1 — shared secrets for the /webhooks/sonarr and /webhooks/radarr
    # routes (server.py). Not the bearer token: Sonarr/Radarr can't send
    # one, and confirmed live against both projects' actual notification
    # settings (WebhookSettings.cs, both repos) that they support a
    # user-defined custom HTTP header on outgoing webhooks — so this rides
    # the same header-based shape as the bearer token, just its own header
    # name and its own per-service secret (Sonarr's compromise doesn't
    # expose Radarr's), rather than the URL-embedded-secret pattern
    # originally assumed in todo.md before this was checked. Optional, same
    # "not configured = route stays closed" treatment as everything else in
    # this dataclass — checked in server.py, not here.
    sonarr_webhook_secret: str | None = None
    radarr_webhook_secret: str | None = None
    # Path to the Starfleet web client's `src/` directory — mounted at /ui
    # by server.py so the browser app is served from the same origin as the
    # GraphQL endpoint (no CORS needed). Not a secret — plain env var only,
    # same treatment as sonarr_url/home_timezone. Not set means no /ui route.
    web_root: Path | None = None


def _resolve_secret(value: str | None, env_var: str) -> str | None:
    """File (lowest) < plain env var < `<env_var>_FILE`-pointed secret
    file (highest) — resolved 2026-08-09, A.23 consolidation audit.
    Plaintext `lcars.ini` alone doesn't fit a headless Docker deployment
    as well as Compose's own `secrets:` mechanism, which mounts each
    secret as a file (typically under `/run/secrets/<name>`) rather than
    baking it into an env var or a file this app itself manages. A
    `<VAR>_FILE` env var pointing at that mounted file — the same
    convention the official postgres/mysql Docker images use — wins over
    everything else when set, since it's the most explicit,
    deployment-time-chosen source. `lcars.ini` isn't removed: some
    values (`anilist_access_token`, minted interactively by `lcars
    anilist-login`) are written by LCARS itself at runtime, which a
    read-only secret mount can't support — see save_anilist_token()
    below. Trailing whitespace/newline is stripped: a mounted secret
    file almost always ends in one, and a bearer token silently
    including it would fail every auth check with no obvious reason
    why."""
    value = os.environ.get(env_var, value)
    file_path = os.environ.get(f"{env_var}_FILE")
    if file_path:
        value = Path(file_path).read_text().strip()
    return value


def load_config(config_path: Path = CONFIG_PATH) -> Config:
    """File < env < env `_FILE` (Docker secret) precedence — see
    _resolve_secret() above for the A.23 addition; everything else
    matches aniq's own load_config() shape unchanged."""
    cfg = Config()
    if config_path.exists():
        parser = configparser.ConfigParser()
        parser.read(config_path)
        if parser.has_section("lcars"):
            cfg.bearer_token = parser["lcars"].get("bearer_token", fallback=None)
            db_path = parser["lcars"].get("db_path", fallback=None)
            if db_path is not None:
                cfg.db_path = Path(db_path)
            cfg.sonarr_url = parser["lcars"].get("sonarr_url", fallback=None)
            cfg.sonarr_api_key = parser["lcars"].get("sonarr_api_key", fallback=None)
            cfg.jellyfin_url = parser["lcars"].get("jellyfin_url", fallback=None)
            cfg.jellyfin_api_key = parser["lcars"].get("jellyfin_api_key", fallback=None)
            cfg.jellyfin_user = parser["lcars"].get("jellyfin_user", fallback=None)
            cfg.jellyfin_public_url = parser["lcars"].get("jellyfin_public_url", fallback=None)
            cfg.jellyfin_sync = parser["lcars"].get("jellyfin_sync", fallback=None)
            cfg.jellyfin_import_since = parser["lcars"].get("jellyfin_import_since", fallback=None)
            cfg.sonarr_public_url = parser["lcars"].get("sonarr_public_url", fallback=None)
            cfg.radarr_url = parser["lcars"].get("radarr_url", fallback=None)
            cfg.radarr_api_key = parser["lcars"].get("radarr_api_key", fallback=None)
            cfg.radarr_public_url = parser["lcars"].get("radarr_public_url", fallback=None)
            cfg.sonarr_anime_root_folder = parser["lcars"].get(
                "sonarr_anime_root_folder", fallback=None
            )
            cfg.sonarr_tv_root_folder = parser["lcars"].get("sonarr_tv_root_folder", fallback=None)
            cfg.sonarr_anime_quality_profile = parser["lcars"].get(
                "sonarr_anime_quality_profile", fallback=None
            )
            cfg.sonarr_anime_quality_profile_id = parser["lcars"].getint(
                "sonarr_anime_quality_profile_id", fallback=None
            )
            cfg.sonarr_tv_quality_profile = parser["lcars"].get(
                "sonarr_tv_quality_profile", fallback=None
            )
            cfg.sonarr_tv_quality_profile_id = parser["lcars"].getint(
                "sonarr_tv_quality_profile_id", fallback=None
            )
            cfg.radarr_root_folder = parser["lcars"].get("radarr_root_folder", fallback=None)
            cfg.radarr_quality_profile = parser["lcars"].get(
                "radarr_quality_profile", fallback=None
            )
            cfg.radarr_quality_profile_id = parser["lcars"].getint(
                "radarr_quality_profile_id", fallback=None
            )
            cfg.anilist_client_id = parser["lcars"].get("anilist_client_id", fallback=None)
            cfg.anilist_client_secret = parser["lcars"].get("anilist_client_secret", fallback=None)
            cfg.anilist_access_token = parser["lcars"].get("anilist_access_token", fallback=None)
            cfg.home_timezone = parser["lcars"].get("home_timezone", fallback=cfg.home_timezone)
            cfg.tmdb_api_key = parser["lcars"].get("tmdb_api_key", fallback=None)
            cfg.tvdb_api_key = parser["lcars"].get("tvdb_api_key", fallback=None)
            cfg.fanart_api_key = parser["lcars"].get("fanart_api_key", fallback=None)
            cfg.doesthedogdie_api_key = parser["lcars"].get("doesthedogdie_api_key", fallback=None)
            cfg.doesthedogdie_refresh_api_key = parser["lcars"].get(
                "doesthedogdie_refresh_api_key", fallback=None)
            cfg.list_adds_enabled = parser["lcars"].getboolean("list_adds_enabled", fallback=False)
            cfg.list_intake_enabled = parser["lcars"].getboolean(
                "list_intake_enabled", fallback=False)
            cfg.external_writes = parser["lcars"].get("external_writes", fallback="capture")
            cfg.tvdb_replace = parser["lcars"].get("tvdb_replace", fallback="review")
            cfg.mal_client_id = parser["lcars"].get("mal_client_id", fallback=None)
            cfg.mal_client_secret = parser["lcars"].get("mal_client_secret", fallback=None)
            cfg.mal_access_token = parser["lcars"].get("mal_access_token", fallback=None)
            cfg.mal_refresh_token = parser["lcars"].get("mal_refresh_token", fallback=None)
            cfg.mal_token_refreshed_at = parser["lcars"].get(
                "mal_token_refreshed_at", fallback=None
            )
            cfg.sonarr_webhook_secret = parser["lcars"].get("sonarr_webhook_secret", fallback=None)
            cfg.radarr_webhook_secret = parser["lcars"].get("radarr_webhook_secret", fallback=None)
    cfg.bearer_token = _resolve_secret(cfg.bearer_token, "LCARS_BEARER_TOKEN")
    env_db_path = os.environ.get("LCARS_DB_PATH")
    if env_db_path is not None:
        cfg.db_path = Path(env_db_path)
    cfg.sonarr_url = os.environ.get("LCARS_SONARR_URL", cfg.sonarr_url)  # not a secret
    cfg.sonarr_api_key = _resolve_secret(cfg.sonarr_api_key, "LCARS_SONARR_API_KEY")
    cfg.jellyfin_url = os.environ.get("LCARS_JELLYFIN_URL", cfg.jellyfin_url)  # not a secret
    cfg.jellyfin_api_key = _resolve_secret(cfg.jellyfin_api_key, "LCARS_JELLYFIN_API_KEY")
    cfg.jellyfin_user = os.environ.get("LCARS_JELLYFIN_USER", cfg.jellyfin_user)  # not a secret
    cfg.jellyfin_public_url = os.environ.get(  # not a secret
        "LCARS_JELLYFIN_PUBLIC_URL", cfg.jellyfin_public_url)
    cfg.jellyfin_sync = os.environ.get("LCARS_JELLYFIN_SYNC", cfg.jellyfin_sync)
    cfg.jellyfin_import_since = os.environ.get(
        "LCARS_JELLYFIN_IMPORT_SINCE", cfg.jellyfin_import_since)
    cfg.sonarr_public_url = os.environ.get(  # not a secret
        "LCARS_SONARR_PUBLIC_URL", cfg.sonarr_public_url
    )
    cfg.radarr_url = os.environ.get("LCARS_RADARR_URL", cfg.radarr_url)  # not a secret
    cfg.radarr_api_key = _resolve_secret(cfg.radarr_api_key, "LCARS_RADARR_API_KEY")
    cfg.radarr_public_url = os.environ.get(  # not a secret
        "LCARS_RADARR_PUBLIC_URL", cfg.radarr_public_url
    )
    # B.21 — none of these six are secrets (paths and integer ids), same
    # plain-env-var-override treatment as sonarr_url/radarr_url above.
    cfg.sonarr_anime_root_folder = os.environ.get(
        "LCARS_SONARR_ANIME_ROOT_FOLDER", cfg.sonarr_anime_root_folder
    )
    cfg.sonarr_tv_root_folder = os.environ.get(
        "LCARS_SONARR_TV_ROOT_FOLDER", cfg.sonarr_tv_root_folder
    )
    env_sonarr_anime_qp = os.environ.get("LCARS_SONARR_ANIME_QUALITY_PROFILE_ID")
    if env_sonarr_anime_qp is not None:
        cfg.sonarr_anime_quality_profile_id = int(env_sonarr_anime_qp)
    env_sonarr_tv_qp = os.environ.get("LCARS_SONARR_TV_QUALITY_PROFILE_ID")
    if env_sonarr_tv_qp is not None:
        cfg.sonarr_tv_quality_profile_id = int(env_sonarr_tv_qp)
    cfg.radarr_root_folder = os.environ.get("LCARS_RADARR_ROOT_FOLDER", cfg.radarr_root_folder)
    env_radarr_qp = os.environ.get("LCARS_RADARR_QUALITY_PROFILE_ID")
    if env_radarr_qp is not None:
        cfg.radarr_quality_profile_id = int(env_radarr_qp)
    cfg.anilist_client_id = _resolve_secret(cfg.anilist_client_id, "LCARS_ANILIST_CLIENT_ID")
    cfg.anilist_client_secret = _resolve_secret(
        cfg.anilist_client_secret, "LCARS_ANILIST_CLIENT_SECRET"
    )
    cfg.anilist_access_token = _resolve_secret(
        cfg.anilist_access_token, "LCARS_ANILIST_ACCESS_TOKEN"
    )
    cfg.home_timezone = os.environ.get("LCARS_HOME_TIMEZONE", cfg.home_timezone)  # not a secret
    cfg.external_writes = os.environ.get("LCARS_EXTERNAL_WRITES", cfg.external_writes)
    cfg.tmdb_api_key = _resolve_secret(cfg.tmdb_api_key, "LCARS_TMDB_API_KEY")
    cfg.tvdb_api_key = _resolve_secret(cfg.tvdb_api_key, "LCARS_TVDB_API_KEY")
    cfg.fanart_api_key = _resolve_secret(cfg.fanart_api_key, "LCARS_FANART_API_KEY")
    cfg.doesthedogdie_api_key = _resolve_secret(
        cfg.doesthedogdie_api_key, "LCARS_DOESTHEDOGDIE_API_KEY")
    cfg.doesthedogdie_refresh_api_key = _resolve_secret(
        cfg.doesthedogdie_refresh_api_key, "LCARS_DOESTHEDOGDIE_REFRESH_API_KEY")
    cfg.mal_client_id = _resolve_secret(cfg.mal_client_id, "LCARS_MAL_CLIENT_ID")
    cfg.mal_client_secret = _resolve_secret(cfg.mal_client_secret, "LCARS_MAL_CLIENT_SECRET")
    cfg.mal_access_token = _resolve_secret(cfg.mal_access_token, "LCARS_MAL_ACCESS_TOKEN")
    cfg.mal_refresh_token = _resolve_secret(cfg.mal_refresh_token, "LCARS_MAL_REFRESH_TOKEN")
    cfg.sonarr_webhook_secret = _resolve_secret(
        cfg.sonarr_webhook_secret, "LCARS_SONARR_WEBHOOK_SECRET"
    )
    cfg.radarr_webhook_secret = _resolve_secret(
        cfg.radarr_webhook_secret, "LCARS_RADARR_WEBHOOK_SECRET"
    )
    # mal_token_refreshed_at isn't a secret (a plain timestamp) — same
    # non-secret treatment sonarr_url/radarr_url/home_timezone already get.
    cfg.mal_token_refreshed_at = os.environ.get(
        "LCARS_MAL_TOKEN_REFRESHED_AT", cfg.mal_token_refreshed_at
    )
    # web_root — not a secret, plain ini key + env var override.
    # (ini read inline here since parser is scoped to the config_path.exists() block above)
    if config_path.exists():
        _p = configparser.ConfigParser()
        _p.read(config_path)
        if _p.has_section("lcars"):
            raw = _p["lcars"].get("web_root", fallback=None)
            if raw:
                cfg.web_root = Path(raw).expanduser()
    env_web_root = os.environ.get("LCARS_WEB_ROOT")
    if env_web_root:
        cfg.web_root = Path(env_web_root).expanduser()
    return cfg


# A.8 — module-level singleton, same pattern as db.py's _connection: resolvers
# need Sonarr/Radarr credentials to fetch metadata, but sync resolvers (§11.2)
# have no per-request DI mechanism of their own (context_value only carries
# the X-LCARS-Client header, server.py). Set once at startup (create_app()),
# read from metadata.py's fetch orchestration.
_current: Config | None = None


def set_current(cfg: Config) -> None:
    global _current
    _current = cfg


def get_current() -> Config:
    """Raises if set_current() hasn't run yet — a programming error
    (missing app startup), not a recoverable condition. Mirrors
    db.get_connection()'s own same-shaped guard."""
    if _current is None:
        raise RuntimeError("lcars.config.set_current() must be called before get_current()")
    return _current


def save_bearer_token(token: str, config_path: Path = CONFIG_PATH) -> None:
    """Merge-not-overwrite, chmod 600 — same pattern as aniq's own
    save_anilist_credentials()/save_trakt_credentials()."""
    parser = configparser.ConfigParser()
    if config_path.exists():
        parser.read(config_path)
    if not parser.has_section("lcars"):
        parser.add_section("lcars")
    parser["lcars"]["bearer_token"] = token
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w") as f:
        parser.write(f)
    config_path.chmod(0o600)


def save_anilist_token(token: str, config_path: Path = CONFIG_PATH) -> None:
    """A.9 — saved by `lcars anilist-login` (cli.py) once the OAuth
    exchange succeeds. Same merge-not-overwrite/chmod-600 shape as
    save_bearer_token() above."""
    parser = configparser.ConfigParser()
    if config_path.exists():
        parser.read(config_path)
    if not parser.has_section("lcars"):
        parser.add_section("lcars")
    parser["lcars"]["anilist_access_token"] = token
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w") as f:
        parser.write(f)
    config_path.chmod(0o600)


def save_mal_tokens(access_token: str, refresh_token: str, config_path: Path = CONFIG_PATH) -> None:
    """B.10 — saved both by `lcars mal-login` (cli.py, the initial
    exchange) and by `refreshMalTokenIfDue` (resolvers.py, every
    proactive refresh) — both halves of the pair are always written
    together, never just the access token, since MAL's own refresh-
    rotation behavior is ambiguous (mal_client.py's own module
    docstring) and this is correct regardless of which way it turns
    out to behave. Also stamps `mal_token_refreshed_at` — the due-gate
    `refreshMalTokenIfDue` reads back on its next call. Same merge-not-
    overwrite/chmod-600 shape as save_bearer_token()/save_anilist_
    token() above.

    **A real tension flagged, not silently hit in production**:
    `_resolve_secret`'s env/`_FILE` precedence (A.23) means an
    env-supplied `LCARS_MAL_ACCESS_TOKEN`/`_REFRESH_TOKEN` would
    silently outrank whatever this function just wrote to `lcars.ini`
    on the *next* `load_config()` call — the exact tension this
    module's own `_resolve_secret` docstring already names for
    `anilist_access_token` ("written by LCARS itself at runtime, which
    a read-only secret mount can't support"). Not a new problem this
    function introduces, and not solved differently here — same
    accepted tradeoff, just worth restating since MAL's token
    genuinely does get rewritten on a live schedule (weekly-ish),
    unlike AniList's essentially-static one."""
    parser = configparser.ConfigParser()
    if config_path.exists():
        parser.read(config_path)
    if not parser.has_section("lcars"):
        parser.add_section("lcars")
    parser["lcars"]["mal_access_token"] = access_token
    parser["lcars"]["mal_refresh_token"] = refresh_token
    parser["lcars"]["mal_token_refreshed_at"] = util.now_utc_iso()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w") as f:
        parser.write(f)
    config_path.chmod(0o600)
