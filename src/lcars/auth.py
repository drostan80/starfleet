"""Web UI authentication — login gate for the HTML client.

Cookie-based session auth, independent of the GraphQL bearer-token
middleware.  Endpoints are plain Starlette route handlers mounted
before the bearer-token-protected GraphQL catch-all in server.py.

Session flow:
  1. POST /auth/login  → validate credentials → Set-Cookie: sf_session
  2. GET  /auth/check  → nginx auth_request target → 200 or 401
     (also accepts `Authorization: Bearer <token>` — A0, native code
     has no cookie jar)
  3. POST /auth/logout → delete session row + clear cookie

A0 (Android app plan, DESIGN.md §8) — lcars_token/tmdb_api_key are
served by GET /auth/settings straight from LCARS config, never typed
by a user or stored in `web_setting`; lcars_url/home_server_host are
derived client-side (location.origin/location.hostname). The
`web_setting` table holds the genuinely-shared settings
(SHARED_SETTING_KEYS: the default design, 2026-12-23). Machine-specific settings
(mpv helper URL) stay in localStorage on the client.
"""

from __future__ import annotations

import hmac
import secrets
from datetime import UTC, datetime, timedelta

import bcrypt
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from lcars import config, db, ids

# Session cookie config.
COOKIE_NAME = "sf_session"
SESSION_TTL_DAYS = 30
# Allowed shared-setting keys — everything else stays in localStorage.
# A0 (Android app plan, DESIGN.md §8): lcars_url/lcars_token/home_server_host/
# tmdb_api_key are now derived or served from LCARS config instead of being
# typed by a user and shared via this table.
# default_design (user 2026-12-23): the design used by every device that has not
# picked its own with the switcher (ui/src/js/design.js owns the list of designs).
SHARED_SETTING_KEYS: frozenset[str] = frozenset({"default_design"})


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _session_expires() -> str:
    return (datetime.now(UTC) + timedelta(days=SESSION_TTL_DAYS)).isoformat()


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_TTL_DAYS * 86400,
        httponly=True,
        samesite="strict",
        path="/",
        # No secure=True — LAN HTTP, not HTTPS.
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def _get_session_user(request: Request):
    """Return the user row for the session cookie, or None."""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    conn = db.get_connection()
    now = _now_iso()
    row = conn.execute(
        "SELECT ws.user_id, ws.expires_at, wu.username"
        " FROM web_session ws"
        " JOIN web_user wu ON wu.id = ws.user_id"
        " WHERE ws.token = ? AND ws.expires_at > ?",
        (token, now),
    ).fetchone()
    if row is None:
        return None
    # Slide the expiry only when less than half the TTL remains —
    # avoids an fsync on every auth_request (fired on every nginx hit).
    halfway = (datetime.now(UTC) + timedelta(days=SESSION_TTL_DAYS / 2)).isoformat()
    if row["expires_at"] < halfway:
        conn.execute(
            "UPDATE web_session SET expires_at = ? WHERE token = ?",
            (_session_expires(), token),
        )
        conn.commit()
    return row


def _purge_expired_sessions(conn) -> None:
    """Delete expired sessions — lightweight housekeeping."""
    conn.execute("DELETE FROM web_session WHERE expires_at < ?", (_now_iso(),))


def _bearer_ok(request: Request) -> bool:
    """A0 — native code (no cookie jar) authenticates with the same static
    bearer GraphQL already accepts (BearerTokenMiddleware, server.py),
    compared the same constant-time way."""
    cfg = config.get_current()
    if not cfg.bearer_token:
        return False
    presented = request.headers.get("authorization", "")
    expected = f"Bearer {cfg.bearer_token}"
    return hmac.compare_digest(presented, expected)


# ── Route handlers ───────────────────────────────────────────────


async def login(request: Request) -> Response:
    """POST /auth/login — validate credentials, issue session cookie."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid request body"}, status_code=400)

    username = (body.get("username") or "").strip()
    password = (body.get("password") or "")
    if not username or not password:
        return JSONResponse({"error": "username and password required"}, status_code=400)

    conn = db.get_connection()
    user = conn.execute(
        "SELECT id, username, password FROM web_user WHERE username = ? COLLATE NOCASE",
        (username,),
    ).fetchone()

    if user is None or not bcrypt.checkpw(
        password.encode("utf-8"), user["password"].encode("utf-8")
    ):
        return JSONResponse({"error": "invalid credentials"}, status_code=401)

    # Create session.
    _purge_expired_sessions(conn)
    token = secrets.token_hex(32)
    now = _now_iso()
    conn.execute(
        "INSERT INTO web_session (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token, user["id"], now, _session_expires()),
    )
    conn.commit()

    resp = JSONResponse({"ok": True, "username": user["username"]})
    _set_session_cookie(resp, token)
    return resp


async def logout(request: Request) -> Response:
    """POST /auth/logout — delete session, clear cookie."""
    token = request.cookies.get(COOKIE_NAME)
    if token:
        conn = db.get_connection()
        conn.execute("DELETE FROM web_session WHERE token = ?", (token,))
        conn.commit()
    resp = JSONResponse({"ok": True})
    _clear_session_cookie(resp)
    return resp


async def check(request: Request) -> Response:
    """GET /auth/check — nginx auth_request target. Accepts either a valid
    session cookie (browser) or the static bearer token (native code, A0)."""
    if _bearer_ok(request):
        return Response(status_code=200)
    user = _get_session_user(request)
    if user is None:
        return Response(status_code=401)
    return Response(status_code=200)


async def settings_handler(request: Request) -> Response:
    """GET/PUT /auth/settings — shared settings CRUD."""
    user = _get_session_user(request)
    if user is None:
        return JSONResponse({"error": "not authenticated"}, status_code=401)

    conn = db.get_connection()

    if request.method == "GET":
        # A0 — lcars_token/tmdb_api_key are served from LCARS config, never
        # typed by a user: nobody enters a token anywhere (DESIGN.md §8).
        cfg = config.get_current()
        result: dict[str, str | None] = {
            "lcars_token": cfg.bearer_token,
            "tmdb_api_key": cfg.tmdb_api_key,
        }
        if SHARED_SETTING_KEYS:
            rows = conn.execute(
                "SELECT key, value FROM web_setting WHERE key IN ({})".format(
                    ",".join("?" for _ in SHARED_SETTING_KEYS)
                ),
                tuple(SHARED_SETTING_KEYS),
            ).fetchall()
            result.update({r["key"]: r["value"] for r in rows})
        return JSONResponse(result)

    # PUT
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid request body"}, status_code=400)

    for key in SHARED_SETTING_KEYS & body.keys():
        value = body[key]
        if value is not None:
            conn.execute(
                "INSERT INTO web_setting (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
        else:
            # Explicitly null: remove it. An absent key is left alone.
            conn.execute("DELETE FROM web_setting WHERE key = ?", (key,))
    conn.commit()
    return JSONResponse({"ok": True})


async def me(request: Request) -> Response:
    """GET /auth/me — current user info."""
    user = _get_session_user(request)
    if user is None:
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    return JSONResponse({"username": user["username"]})


async def about(request: Request) -> Response:
    """GET /auth/about — the running version and the changelog (settings page, 2026-12-18)."""
    if _get_session_user(request) is None and not _bearer_ok(request):
        return JSONResponse({"error": "not authenticated"}, status_code=401)
    from lcars import changelog

    return JSONResponse({"version": changelog.app_version(), "changelog": changelog.load()})


async def setup(request: Request) -> Response:
    """GET/POST /auth/setup — first-time account creation.

    GET  → {"needs_setup": true/false}
    POST → create first user (only works when 0 users exist)
    """
    conn = db.get_connection()

    if request.method == "GET":
        count = conn.execute("SELECT count(*) FROM web_user").fetchone()[0]
        return JSONResponse({"needs_setup": count == 0})

    # POST — create first user.
    count = conn.execute("SELECT count(*) FROM web_user").fetchone()[0]
    if count > 0:
        return JSONResponse(
            {"error": "setup already completed — use the login form"},
            status_code=409,
        )

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid request body"}, status_code=400)

    username = (body.get("username") or "").strip()
    password = (body.get("password") or "")
    if not username or not password:
        return JSONResponse({"error": "username and password required"}, status_code=400)
    if len(password) < 6:
        return JSONResponse({"error": "password must be at least 6 characters"}, status_code=400)

    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    now = _now_iso()
    user_id = ids.generate_id(conn, "u")
    conn.execute(
        "INSERT INTO web_user (id, username, password, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (user_id, username, hashed, now, now),
    )

    # Create session.
    token = secrets.token_hex(32)
    conn.execute(
        "INSERT INTO web_session (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token, user_id, now, _session_expires()),
    )
    conn.commit()

    resp = JSONResponse({"ok": True, "username": username})
    _set_session_cookie(resp, token)
    return resp


async def change_password(request: Request) -> Response:
    """POST /auth/change-password — authenticated password change."""
    user = _get_session_user(request)
    if user is None:
        return JSONResponse({"error": "not authenticated"}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid request body"}, status_code=400)

    current_password = body.get("current_password", "")
    new_password = body.get("new_password", "")
    if not current_password or not new_password:
        return JSONResponse(
            {"error": "current_password and new_password required"}, status_code=400
        )
    if len(new_password) < 6:
        return JSONResponse({"error": "password must be at least 6 characters"}, status_code=400)

    conn = db.get_connection()
    row = conn.execute(
        "SELECT password FROM web_user WHERE id = ?", (user["user_id"],)
    ).fetchone()
    if not bcrypt.checkpw(
        current_password.encode("utf-8"), row["password"].encode("utf-8")
    ):
        return JSONResponse({"error": "current password is incorrect"}, status_code=401)

    hashed = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    conn.execute(
        "UPDATE web_user SET password = ?, updated_at = ? WHERE id = ?",
        (hashed, _now_iso(), user["user_id"]),
    )
    conn.commit()
    return JSONResponse({"ok": True})
