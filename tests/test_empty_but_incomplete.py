"""An item-less poll the adapter calls incomplete is `partial`, not `empty`.

Found in review of D27. `run.poll` used to test for no items first, so a poll that
returned nothing was `empty` even when the adapter had set `incomplete` - and `empty`
does not stop `close_missing` when a sibling source of the same employer answered `ok`.
The real path: a Workday board that declares a total of 2 and serves an empty first
page. The shortfall is within `_tolerable`, so `fetch` returns [] with `incomplete` set
and a note saying nothing is closed from this poll - and the poll, recorded `empty`,
let the sibling's `ok` close the board's postings, against its own note.

Through `run.execute_in`, over the real `WorkdayAdapter` on an offline stand-in board,
beside a stand-in sibling route that always answers. Every name here is invented.
"""
from __future__ import annotations

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import workday
from vedetta.adapters.base import RawPosting
from vedetta.adapters.workday import WorkdayAdapter
from vedetta.digest import render

ENDPOINT = "https://bottega.invalid/wday/cxs/bottega/Careers/jobs"


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _Client:
    """The Workday listing: `entries` served on the first page, `total` declared."""

    def __init__(self, entries, total):
        self.entries, self.total = entries, total

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        return _Response({"jobPostings": self.entries[json["offset"]:][:json["limit"]],
                          "total": self.total})

    def get(self, url):
        return _Response({"jobPostingInfo": {"jobDescription": "<p>Advert.</p>",
                                             "location": "Dublin, Ireland"}})


class _Sibling:
    """A second route to the same employer, answering `ok` every run."""
    platform = "sibling"

    def __init__(self):
        self.notes = []
        self.incomplete = False

    def identify(self, source):
        pass

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return [RawPosting(platform_key="s-1", title="Cellar Hand",
                           location="Nowhere")]


def _entry(i):
    return {"title": f"Role {i}", "externalPath": f"/job/Dublin/Role-{i}",
            "locationsText": "Dublin, Ireland", "postedOn": "Posted Today"}


def _world(tmp_path, offline_config, monkeypatch):
    monkeypatch.setattr(workday, "POLITE_DELAY", 0)
    board = {"entries": [], "total": 0}
    cls = type("_WorkdayOffline", (WorkdayAdapter,),
               {"client": lambda self: _Client(list(board["entries"]),
                                                board["total"])})
    monkeypatch.setitem(run_mod.ADAPTERS, "workday", cls)
    monkeypatch.setitem(run_mod.ADAPTERS, "sibling", _Sibling)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (70, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "enabled, verified_on) VALUES (70, 70, 'workday', 'bottega', ?, 1, "
                 "'2026-01-01')", (ENDPOINT,))
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                 "enabled, verified_on) VALUES (71, 70, 'sibling', 'bottega', 1, "
                 "'2026-01-01')")
    conn.commit()

    def run(entries, total):
        board["entries"], board["total"] = entries, total
        run_id = run_mod.start_run(conn, trigger="test", seeding=False)
        return run_id, run_mod.execute_in(conn, cfg, run_id)

    return conn, run


def _poll(conn, run_id):
    return tuple(conn.execute("SELECT outcome, item_count, note FROM source_poll "
                              "WHERE run_id=? AND source_id=70", (run_id,)).fetchone())


def _open_roles(conn):
    return {r[0] for r in conn.execute(
        "SELECT title FROM posting WHERE closed_run IS NULL AND title LIKE 'Role %'")}


def test_an_empty_listing_the_adapter_calls_incomplete_closes_nothing(
        tmp_path, offline_config, monkeypatch):
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    run([_entry(0), _entry(1)], 2)
    assert _open_roles(conn) == {"Role 0", "Role 1"}

    run_id, report = run([], 2)
    sibling = conn.execute("SELECT outcome FROM source_poll WHERE run_id=? AND "
                           "source_id=71", (run_id,)).fetchone()[0]
    assert sibling == "ok", "the sibling answered: only the short poll holds closures"
    # The harm first: what was closed, then what the poll was recorded as.
    assert report["closed"] == 0, report["closed"]
    assert _open_roles(conn) == {"Role 0", "Role 1"}, (
        "the note says nothing is closed from this poll, and nothing was")
    outcome, count, note = _poll(conn, run_id)
    assert (outcome, count) == ("partial", 0), (outcome, count, note)
    assert "nothing is closed from this poll" in note, note
    assert conn.execute("SELECT health FROM source WHERE id=70").fetchone()[0] == \
        "partial"
    lines = render.render_text(report).splitlines()
    at = lines.index("  SHORT   Bottega (workday)")
    assert "listing was 2 short of its declared 2 postings" in lines[at + 1]
    assert "EMPTY   Bottega (workday)" not in "\n".join(lines)


def test_a_plain_empty_listing_is_still_empty_and_closes_beside_an_ok_sibling(
        tmp_path, offline_config, monkeypatch):
    """Unchanged: a board that declares nothing and serves nothing is `empty`, and
    with a sibling route answering `ok` its postings close, as they always have."""
    conn, run = _world(tmp_path, offline_config, monkeypatch)
    run([_entry(0), _entry(1)], 2)

    run_id, report = run([], 0)
    assert _poll(conn, run_id) == ("empty", 0, None)
    assert report["closed"] == 2
    assert _open_roles(conn) == set()
    assert "  EMPTY   Bottega (workday) - a board with no postings, or a wrong " \
        "identifier" in render.render_text(report).splitlines()


def test_an_ashby_board_of_only_keyless_and_unlisted_postings_closes_nothing(
        tmp_path, offline_config, monkeypatch):
    """The second real path: every entry is keyless or unlisted, at least one of each,
    so the Ashby adapter returns no items with `incomplete` set by the keyless one
    (not `all ... without an 'id'`, which raises). Read after `empty`, this was
    `empty`, and the sibling's `ok` closed the board."""
    import httpx
    from vedetta.adapters.ashby import AshbyAdapter

    board = {"jobs": []}
    monkeypatch.setattr(AshbyAdapter, "client", lambda self: httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=board))))
    monkeypatch.setitem(run_mod.ADAPTERS, "sibling", _Sibling)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (70, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, enabled, "
                 "verified_on) VALUES (70, 70, 'ashby', 'bottega', 1, '2026-01-01')")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, enabled, "
                 "verified_on) VALUES (71, 70, 'sibling', 'bottega', 1, '2026-01-01')")
    conn.commit()

    def job(i, **over):
        return {"id": f"id-{i}", "title": f"Role {i}", "location": "Dublin",
                "isListed": True, "jobUrl": f"https://jobs.invalid/bottega/id-{i}",
                "descriptionPlain": "Advert.", **over}

    def run():
        run_id = run_mod.start_run(conn, trigger="test", seeding=False)
        return run_id, run_mod.execute_in(conn, cfg, run_id)

    board["jobs"] = [job(0), job(1)]
    run()
    board["jobs"] = [job(0, id=None), job(1, isListed=False)]
    run_id, report = run()
    assert report["closed"] == 0
    assert _open_roles(conn) == {"Role 0", "Role 1"}
    outcome, count, note = _poll(conn, run_id)
    assert (outcome, count) == ("partial", 0), (outcome, count, note)
    assert "without an 'id'" in note and "isListed=false" in note, note
    assert "  SHORT   Bottega (ashby)" in render.render_text(report).splitlines()
