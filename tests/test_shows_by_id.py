"""showsById: a list whose episodes share shows asks for each show once."""

import sqlite3

from lcars import db, resolvers


def test_each_show_once_in_order_and_unknown_ones_left_out(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE show (id TEXT PRIMARY KEY, title_english TEXT)")
    conn.executemany("INSERT INTO show VALUES (?, ?)", [("s-a", "A"), ("s-b", "B")])
    monkeypatch.setattr(db, "get_connection", lambda: conn)
    found = resolvers.resolve_shows_by_id(None, None, ["s-b", "s-a", "s-none", "s-b"])
    assert [s["id"] for s in found] == ["s-b", "s-a"]
