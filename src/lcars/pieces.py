"""Long background jobs, one piece at a time.

LCARS answers everything on one thread and one connection (db.py), so a job of a minute used to
freeze the site for a minute (2026-12-23: 22 to 66 s, several times an hour). Such a job is
written as a generator that yields wherever it can be interrupted; `run` commits there and lets
the waiting requests through. Still one thread and one connection: no request ever sees a
half-written step, and no two of these jobs overlap.

A step must therefore re-read what it needs after a `yield`: somebody may have changed it.
`all_at_once` runs the same generator without stopping (tests, scripts, the command line).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Generator

log = logging.getLogger("lcars.pieces")

HOLD_SECONDS = 0.4  # shorter pieces are run together
REST_SECONDS = 0.05  # long enough for the requests that queued up to be answered
SLOW_SECONDS = 3.0  # a piece (or a request, server.py) worth a line in the log

_one_job = asyncio.Lock()


def all_at_once(steps: Generator):
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


async def run(conn, name: str, steps: Generator):
    async with _one_job:
        since = time.monotonic()
        where = "start"
        while True:
            try:
                label = next(steps)
            except StopIteration as done:
                _note(name, where, "end", since)
                return done.value
            if time.monotonic() - since < HOLD_SECONDS:
                where = label or where
                continue
            _note(name, where, label, since)
            where = label or where
            if conn.in_transaction:
                conn.commit()
            await asyncio.sleep(REST_SECONDS)
            since = time.monotonic()


def _note(name: str, after: str, until: str | None, since: float) -> None:
    held = time.monotonic() - since
    if held >= SLOW_SECONDS:
        log.warning("%s held LCARS for %.1f s (after %s, until %s)", name, held, after, until)
