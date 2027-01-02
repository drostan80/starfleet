"""skip_times: which MAL entry and episode AniSkip is asked for, and which answers are used."""

import httpx
import pytest
from tests.test_part_spans import _eps, _part, conn  # noqa: F401

from lcars import skip_times


def _answer(*found):
    return {"results": [{"skipType": k, "interval": {"startTime": a, "endTime": b},
                         "episodeLength": n} for k, a, b, n in found]}


def _mal(c, zid, mal):
    c.execute("UPDATE season SET mal_id = ? WHERE id = ?", (mal, zid))


def test_an_episode_is_counted_in_its_own_part(conn):  # noqa: F811
    _eps(conn, 24, special_after=[12.5])
    _part(conn, "z-part01", 1, 12, [(1, 12)])
    _part(conn, "z-part02", 2, 12, [(13, 24)])
    _mal(conn, "z-part01", 501)
    _mal(conn, "z-part02", 502)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 12) == (501, 12)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 13) == (502, 1)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 24) == (502, 12)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 25) is None  # not there
    conn.execute("DELETE FROM episode WHERE episode = 15")
    assert skip_times.mal_episode(conn, "s-psp001", 1, 14) == (502, 2)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 16) is None  # one missing before it


def test_a_season_is_counted_to_the_end_of_its_entry(conn):  # noqa: F811
    _eps(conn, 13)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 3) is None  # no entry
    _mal(conn, "z-parent", 500)
    conn.execute("UPDATE season SET episode_total = 12 WHERE id = 'z-parent'")
    assert skip_times.mal_episode(conn, "s-psp001", 1, 12) == (500, 12)
    assert skip_times.mal_episode(conn, "s-psp001", 1, 13) is None


def test_only_a_film_is_asked_without_an_episode(conn):  # noqa: F811
    conn.execute("INSERT INTO show_external_id (show_id, service, external_id, url, created_at)"
                 " VALUES ('s-psp001', 'mal', '77', '', '')")
    assert skip_times.mal_episode(conn, "s-psp001", None, None) is None
    conn.execute("UPDATE show SET media_shape = 'movie'")
    assert skip_times.mal_episode(conn, "s-psp001", None, None) == (77, 1)


def test_times_of_another_release_or_that_make_no_sense_are_left_out():
    assert skip_times.read(_answer(("ed", 1330, 1421, 1438), ("op", 40, 130, 1426)), 1440) == [
        {"kind": "OUTRO", "start": 1330, "end": 1421}]
    assert skip_times.read(_answer(("op", 90, 40, 1440), ("ed", 100, 900, 1440),
                                   ("mixed-op", 0, 90, 1440)), 1440) == []
    assert skip_times.read({"results": [{"skipType": "op"}]}, 1440) == []
    assert skip_times.read(_answer(("ed", 1350, 1442, 1442)), 1440)[0]["end"] == 1440


@pytest.mark.parametrize("code, kept", [(200, 1), (404, 1), (500, 0)])
async def test_an_answer_is_kept_and_a_failure_is_not(conn, code, kept):  # noqa: F811
    _eps(conn, 12)
    _mal(conn, "z-parent", 500)
    asked = []

    def aniskip(request):
        asked.append(str(request.url))
        return httpx.Response(code, json=_answer(("op", 40, 130, 1440)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(aniskip)) as client:
        for _ in range(2):
            got = await skip_times.times(conn, "s-psp001", 1, 2, 1440.3, client)
            assert len(got) == (code == 200)
    assert asked[0] == ("https://api.aniskip.com/v2/skip-times/500/2"
                        "?types=op&types=ed&episodeLength=1440")
    assert len(asked) == (1 if kept else 2)
    assert conn.execute("SELECT COUNT(*) FROM skip_time").fetchone()[0] == kept
