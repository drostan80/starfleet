"""Long background jobs, one piece at a time.

LCARS answers everything on one thread and one connection (db.py), so a job of a minute used to
freeze the site for a minute (2026-12-23: 22 to 66 s, several times an hour). Such a job is
written as a generator that yields wherever it can be interrupted; `run` commits there and lets
the waiting requests through. Still one thread and one connection: no request ever sees a
half-written step, and no two of these jobs overlap.

A step must therefore re-read what it needs after a `yield`: somebody may have changed it.
A step may also yield a function: a request to another service, which must not touch the database.
It runs in a thread while the site goes on, and the `yield` gives back what it returned or raises
what it raised (Does the Dog Die takes up to 5 s for an answer, 2027-01-02).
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


def _next(steps: Generator, answer, error):
    return steps.throw(error) if error else steps.send(answer)


def all_at_once(steps: Generator):
    answer = error = None
    while True:
        try:
            label = _next(steps, answer, error)
        except StopIteration as done:
            return done.value
        answer = error = None
        if callable(label):
            try:
                answer = label()
            except Exception as e:
                error = e


async def run(conn, name: str, steps: Generator):
    async with _one_job:
        since = time.monotonic()
        where = "start"
        answer = error = None
        while True:
            try:
                label = _next(steps, answer, error)
            except StopIteration as done:
                _note(name, where, "end", since)
                return done.value
            answer = error = None
            if callable(label):
                _note(name, where, "a request", since)
                if conn.in_transaction:
                    conn.commit()
                try:
                    answer = await asyncio.to_thread(label)
                except Exception as e:
                    error = e
                where, since = "a request", time.monotonic()
                continue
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
