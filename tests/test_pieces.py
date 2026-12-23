"""Long jobs step aside (pieces.py): others are answered in between, nothing half-written."""

import asyncio
import sqlite3

import pytest

from lcars import pieces


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setattr(pieces, "HOLD_SECONDS", 0)
    monkeypatch.setattr(pieces, "REST_SECONDS", 0.001)
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE t (who TEXT)")
    return c


async def test_others_run_between_pieces_and_find_no_open_transaction(conn):
    seen = []

    def job():
        for _ in range(3):
            conn.execute("INSERT INTO t VALUES ('job')")
            yield "row"
        return "done"

    async def visitor():
        while len(seen) < 3:
            seen.append((conn.in_transaction, conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]))
            await asyncio.sleep(0.001)

    result, _ = await asyncio.gather(pieces.run(conn, "job", job()), visitor())
    assert result == "done"
    assert not any(open_ for open_, _ in seen)
    assert seen[0][1] < 3  # answered before the job had finished


async def test_two_jobs_never_overlap(conn):
    order = []

    def job(name):
        for _ in range(3):
            order.append(name)
            yield name

    await asyncio.gather(pieces.run(conn, "a", job("a")), pieces.run(conn, "b", job("b")))
    assert order == ["a"] * 3 + ["b"] * 3


async def test_a_failing_job_lets_the_next_one_run(conn):
    def bad():
        yield "x"
        raise ValueError("no")

    def good():
        yield "x"
        return 1

    with pytest.raises(ValueError):
        await pieces.run(conn, "bad", bad())
    assert await pieces.run(conn, "good", good()) == 1


async def test_short_pieces_run_together_and_a_long_one_is_logged(conn, monkeypatch, caplog):
    monkeypatch.setattr(pieces, "HOLD_SECONDS", 60)
    monkeypatch.setattr(pieces, "SLOW_SECONDS", 0)

    def job():
        conn.execute("INSERT INTO t VALUES ('job')")
        yield "one"
        assert conn.in_transaction  # not interrupted here
        yield "two"

    await pieces.run(conn, "job", job())
    assert "job held LCARS" in caplog.text


def test_all_at_once_returns_the_result():
    def job():
        yield
        return 5

    assert pieces.all_at_once(job()) == 5
