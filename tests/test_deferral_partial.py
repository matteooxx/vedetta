"""D27: a poll that left adverts unread is `partial`, so nothing of the employer closes.

An adapter that reads an advert per new posting stops at the detail budget (150 on a
run that is not seeding) and declares the rest through `Adapter.deferred()`. That
used to leave the poll `ok`, and `close_missing` then retired every recorded posting
not seen - including each one whose advert was among those left for later. On a real
change of keys on a board larger than the budget that is most of the board, on the
second day; with one old key surviving, on the first. Decided by the operator on
2026-12-08: `deferred()` sets `incomplete`, the poll is `partial` (SHORT in the
digest), and it clears by itself the day the backlog is read.

Driven through `run.execute_in`, as a real run is, over the real `WorkdayAdapter` on
an offline stand-in board. Every employer, host and title here is invented.
"""
from __future__ import annotations

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import workday
from vedetta.adapters.workday import WorkdayAdapter
from vedetta.digest import render

ENDPOINT = "https://bottega.invalid/wday/cxs/bottega/Careers/jobs"
EMPLOYER = "Bottega"
BUDGET = 150
DEFERRAL = "not read and not recorded on this poll"
NOTHING_CLOSED = "Nothing of this employer was closed on this poll"


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _Client:
    """The Workday CXS API for one board: POST pages the listing, GET is the advert,
    which gives the posting its real location - the same on every path."""

    def __init__(self, entries):
        self.entries = entries

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        offset, limit = json["offset"], json["limit"]
        return _Response({"jobPostings": self.entries[offset: offset + limit],
                          "total": len(self.entries)})

    def get(self, url):
        n = url.rsplit("-", 1)[-1]
        return _Response({"jobPostingInfo": {
            "jobDescription": f"<p>Advert {n}.</p>", "location": "Dublin, Ireland"}})


def _entry(i, where="Dublin"):
    """One listing entry. Its key is its path, so `where` is how a test changes the
    key of an opening while its title and location stay the same."""
    return {"title": f"Role {i}", "externalPath": f"/job/{where}/Role-{i}",
            "locationsText": "Dublin, Ireland", "postedOn": "Posted Today"}


def _world(tmp_path, offline_config, monkeypatch):
    """One verified Workday source. Returns the connection and `run(board)`, which
    runs once against that board and returns the report."""
    monkeypatch.setattr(workday, "POLITE_DELAY", 0)
    board: list[dict] = []
    cls = type("_WorkdayOffline", (WorkdayAdapter,),
               {"client": lambda self: _Client(list(board))})
    monkeypatch.setitem(run_mod.ADAPTERS, "workday", cls)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 f"VALUES (70, 'bottega', '{EMPLOYER}', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "enabled, verified_on) VALUES (70, 70, 'workday', 'bottega', ?, 1, "
                 "'2026-01-01')", (ENDPOINT,))
    conn.commit()

    def run(entries):
        board[:] = entries
        run_id = run_mod.start_run(conn, trigger="test", seeding=False)
        return run_id, run_mod.execute_in(conn, cfg, run_id)

    return conn, run


def _poll(conn, run_id) -> tuple:
    return tuple(conn.execute("SELECT outcome, note FROM source_poll WHERE run_id=? "
                              "AND source_id=70", (run_id,)).fetchone())


def _closed(conn) -> dict[str, int]:
    """Title -> closed_run, for every posting closed so far."""
    return dict(conn.execute("SELECT title, closed_run FROM posting "
                             "WHERE closed_run IS NOT NULL").fetchall())


def _postings(conn) -> int:
    return conn.execute("SELECT count(*) FROM posting").fetchone()[0]


def _seed(run, n):
    """The first reading: seeding, so no budget and nothing deferred."""
    run_id, report = run([_entry(i) for i in range(n)])
    assert len(report["seeded"]) == n, len(report["seeded"])
    return run_id


def test_a_poll_with_deferrals_is_short_and_closes_nothing_until_the_drain_ends(
        tmp_path, offline_config, monkeypatch):
    """A recorded posting vanishes on the day new ones exceed the budget. That day the
    poll is `partial`, its note says nothing was closed, and the vanished posting
    stays open; the day the backlog is read the poll is `ok` and it closes."""
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    _seed(run, 151)
    board = [_entry(i) for i in range(1, 151)] + [_entry(i) for i in range(151, 311)]

    run2, report2 = run(board)
    outcome, note = _poll(conn, run2)
    assert outcome == "partial", (outcome, note)
    assert note.startswith(f"10 adverts were {DEFERRAL}: the detail budget of "
                           f"{BUDGET} was spent. {NOTHING_CLOSED}; a later poll "
                           "reads them:"), note
    assert report2["closed"] == 0
    assert _closed(conn) == {}, "Role 0 is gone, but a short poll proves nothing"
    body = render.render_text(report2)
    lines = body.splitlines()
    at = lines.index(f"  SHORT   {EMPLOYER} (workday)")
    assert NOTHING_CLOSED in lines[at + 1], lines[at:at + 2]

    run3, report3 = run(board)
    assert _poll(conn, run3) == ("ok", None)
    assert _closed(conn) == {"Role 0": run3}, "closures resume once the backlog is read"
    assert report3["closed"] == 1
    assert _postings(conn) == 311


def test_a_poll_without_deferrals_is_unchanged(tmp_path, offline_config, monkeypatch):
    """Fewer new postings than the budget: nothing deferred, `ok`, and a posting no
    longer listed closes on that very run, as it always has."""
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    _seed(run, 5)
    run2, report2 = run([_entry(i) for i in range(1, 5)] + [_entry(5)])
    assert _poll(conn, run2) == ("ok", None)
    assert _closed(conn) == {"Role 0": run2}
    assert report2["closed"] == 1
    assert "SHORT" not in render.render_text(report2)


def test_a_key_change_on_a_board_larger_than_the_budget_closes_nothing_while_it_drains(
        tmp_path, offline_config, monkeypatch):
    """D27's case, end to end. 400 postings recorded; then every key changes, and one
    opening (Role 0) really closes. Day one: no key overlaps, R3 marks the poll and 150
    are read; day two: those 150 are known, so R3 is silent, but 150 more are read and
    99 left - before D27 that poll was `ok` and closed the 249 not yet read; day three:
    the last 99, `ok`, and only Role 0 closes. Every other posting kept its record
    throughout: matched on title and location, never created again."""
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    _seed(run, 400)
    moved = [_entry(i, where="Moved") for i in range(1, 400)]

    expected = [("partial", 249), ("partial", 99), ("ok", 0)]
    runs = []
    for day, (outcome, left) in enumerate(expected, 1):
        run_id, report = run(moved)
        runs.append(run_id)
        got, note = _poll(conn, run_id)
        assert got == outcome, (day, got, note)
        if left:
            assert note is not None and f"{left} adverts were {DEFERRAL}" in note, (
                day, note)
            assert NOTHING_CLOSED in note, (day, note)
        assert report["new"] == [] and report["excluded"] == [], (
            day, "a moved posting is matched on title and location, not created")
        if day < 3:
            assert _closed(conn) == {}, (day, _closed(conn))
    assert _closed(conn) == {"Role 0": runs[-1]}
    assert _postings(conn) == 400
    open_titles = {r[0] for r in conn.execute(
        "SELECT title FROM posting WHERE closed_run IS NULL")}
    assert open_titles == {f"Role {i}" for i in range(1, 400)}


def test_one_surviving_key_does_not_let_the_first_day_close_the_unread(
        tmp_path, offline_config, monkeypatch):
    """The other limit of R3: one old key survives, so R3 sees overlap and passes.
    Before D27 that first day was `ok` and closed every posting whose new key was
    left unread. Now the deferral alone makes it `partial`."""
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    _seed(run, 200)
    # Role 0 keeps its key; Roles 1-198 move; Role 199 really closes.
    board = [_entry(0)] + [_entry(i, where="Moved") for i in range(1, 199)]

    run2, report2 = run(board)
    outcome, note = _poll(conn, run2)
    assert outcome == "partial", (outcome, note)
    assert "none of the" not in note, "R3 did not fire: one key overlaps"
    assert f"48 adverts were {DEFERRAL}" in note, note
    assert report2["closed"] == 0 and _closed(conn) == {}

    run3, report3 = run(board)
    assert _poll(conn, run3) == ("ok", None)
    assert _closed(conn) == {"Role 199": run3}
    assert _postings(conn) == 200


def test_seeding_a_board_larger_than_the_budget_defers_nothing(
        tmp_path, offline_config, monkeypatch):
    """A first reading has no budget (`run.poll`), so it never defers and is never
    short on that account: all 400 recorded, `ok`, and the next run `ok` too."""
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    board = [_entry(i) for i in range(400)]
    run1, report1 = run(board)
    assert report1["polls"][0]["seeding"] is True
    assert _poll(conn, run1) == ("ok", None)
    assert len(report1["seeded"]) == 400 and report1["new"] == []
    assert "SHORT" not in render.render_text(report1)
    run2, report2 = run(board)
    assert report2["polls"][0]["seeding"] is False
    assert _poll(conn, run2) == ("ok", None)
    assert _postings(conn) == 400 and _closed(conn) == {}
