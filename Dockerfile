# LCARS — SCOPE.md §11.3. Containerized, deployed as an additional
# service inside the existing Sonarr docker-compose stack (same host as
# Sonarr/Radarr, not a separate machine). This image also makes the
# eventual Python->Rust rewrite (§11.1) a clean drop-in image swap, with
# no change to how it's deployed or how it joins the Sonarr stack.
#
# Originally scaffolded by BUILD_PLAN.md 0.5, ahead of 0.4's CI workflow
# (which needed something to build) — at that point no app code existed
# yet, so the image only needed to build, not run (see git history for
# the placeholder CMD that stood in until A.3). CMD below is real now.

FROM python:3.12-slim AS base

# Matches pyproject.toml's requires-python floor (>=3.12). Pinned to a
# specific minor rather than the 3.14 the local dev venv happens to run,
# for a stable, widely-wheel-covered base — bump deliberately, not by
# accident, once dependencies are proven fine on a newer minor.

WORKDIR /app

# Dependency layer first so it's cached across app-code-only rebuilds.
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --no-cache-dir .

# lcars.db/lcars.ini are runtime state, not baked into the image —
# SCOPE.md §11.2, same reasoning as the .gitignore entries for them.
# Alembic migrations ship in the image so the container can run them
# on startup against a mounted volume.
#
# Credentials (A.23, §8/§11.2): prefer Docker Compose's own `secrets:`
# block over lcars.ini in the Sonarr stack's compose file — mount each
# credential as a file and point LCARS at it via a `<VAR>_FILE` env var,
# e.g.:
#   secrets:
#     lcars_bearer_token: {file: ./secrets/lcars_bearer_token}
#   services:
#     lcars:
#       secrets: [lcars_bearer_token]
#       environment:
#         LCARS_BEARER_TOKEN_FILE: /run/secrets/lcars_bearer_token
# lcars.ini still works (file < env < env `_FILE` precedence,
# config.py) — kept for local/non-Docker runs and for
# anilist_access_token, which `lcars anilist-login` writes to it at
# runtime, something a read-only secret mount can't support.
COPY alembic.ini ./
COPY migrations/ ./migrations/

# The running version (CI passes the tag) and the changelog the settings page shows.
ARG APP_VERSION=dev
ENV LCARS_VERSION=${APP_VERSION}
COPY CHANGELOG.md ./

# Non-root — no reason for this process to run as root inside the
# Sonarr stack.
RUN useradd --create-home --uid 1000 lcars
USER lcars

# Web client — baked into the app image so LCARS can serve it at /ui/
# via LCARS_WEB_ROOT=/ui (Starlette StaticFiles, see server.py), without
# a host bind mount. The lcars user owns it read-only.
COPY --chown=lcars:lcars ui/src/ /ui/

EXPOSE 8000

# Real serve command, landed in A.3 (was a placeholder through 0.5/0.4).
# Runs pending migrations first, against the volume-mounted lcars.db —
# fulfills this file's own comment above about why migrations ship in
# the image at all. `lcars` is the pyproject.toml console script
# (src/lcars/cli.py), binding 0.0.0.0 by default (needed for Docker to
# publish the port on any interface — not a network-topology decision,
# see the standing side-question answer in this project's history).
CMD ["sh", "-c", "alembic upgrade head && lcars"]

# Ops (B.1, SCOPE.md §11.2/§11.3) shares this exact image — `ops` is a
# second console script from the same `pip install .` (src/ops/), needs
# none of the migrations/schema.graphql above (it holds no DB connection
# at all, drives LCARS purely over GraphQL). The compose entry for the
# `ops` service overrides `command` to `ops run` instead of using this
# CMD, and gets its own env (OPS_LCARS_URL/OPS_LCARS_BEARER_TOKEN[_FILE]) —
# see SCOPE.md §11.3's own B.1 addendum for the full compose shape.

# --- Web reverse proxy (nginx) -------------------------------------------
# Separate stage — built as a second image (starfleet:<version>-web) from
# the same CI run. Serves static UI files at /ui/, raw media at /files/,
# and proxies GraphQL to the lcars container. Replaces the bind-mounted
# nginx:alpine + deploy.sh workflow.
FROM nginx:alpine AS web
COPY ui/src/ /ui/
COPY ui/nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
