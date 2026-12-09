"""The runner's guard on what reaches reconcile (`vedetta/boundary.py`, plan step 4).

Runner-level, on the stub-adapter pattern of test_partial_listings.py: a stand-in
adapter registered under the source's platform returns the items under test, and the
whole run - `execute_in`, reconcile, `close_missing` - decides what is recorded.

Every case that refuses a poll also has a posting of the same employer stored by an
earlier run and absent now, so "nothing was closed" is measured, not assumed: without
the guard, these polls are `ok` and that posting is closed.
"""
from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from vedetta import boundary
from vedetta import cli as cli_mod
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import capture
from vedetta.adapters.base import RawPosting
from vedetta.adapters.greenhouse import GreenhouseAdapter
from vedetta.digest import render


def _stub(items_factory):
    """An adapter class whose fetch returns what `items_factory()` builds."""

    class _Stub:
        platform = "stub"
        returned: list = []

        def __init__(self):
            self.notes = []
            self.incomplete = False

        def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
            items = items_factory()
            # A copy of the list, holding the same objects: what fetch handed over,
            # safe from anything that edits the list in place afterwards.
            type(self).returned = list(items)
            return items

    return _Stub


def _item(key, title="Cellar Hand", location="Nowhere", url=None, resighting=False):
    return RawPosting(platform_key=key, title=title, location=location,
                      url=url if url is not None else f"https://bottega.invalid/{key}",
                      resighting=resighting)


@pytest.fixture()
def world(tmp_path, offline_config):
    """A database with one verified `stub` source and an older posting of its
    employer, last seen on an earlier run - the posting a wrong `ok` would close."""
    conn = db_mod.connect(tmp_path / "b.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (1, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, enabled, "
                 "verified_on) VALUES (1, 1, 'stub', 'bottega', 1, '2026-01-01')")
    conn.commit()
    earlier = run_mod.start_run(conn, "test", False)
    conn.execute("INSERT INTO posting (id, employer_id, title, title_norm, "
                 "first_seen_run, last_seen_run) VALUES (900, 1, 'Gone Missing', "
                 "'gone missing', ?, ?)", (earlier, earlier))
    conn.commit()
    cfg = config_mod.load(tmp_path, offline_config)
    yield conn, cfg
    conn.close()


def _run(world, monkeypatch, items_factory):
    conn, cfg = world
    stub = _stub(items_factory)
    monkeypatch.setitem(run_mod.ADAPTERS, "stub", stub)
    run_id = run_mod.start_run(conn, "test", False)
    report = run_mod.execute_in(conn, cfg, run_id)
    row = conn.execute("SELECT outcome, error, http_status FROM source_poll "
                       "WHERE run_id=?", (run_id,)).fetchone()
    created = conn.execute("SELECT count(*) FROM posting WHERE first_seen_run=?",
                           (run_id,)).fetchone()[0]
    return run_id, report, row, created


# --- R1: a key that no longer identifies one opening ------------------------------


def test_several_postings_sharing_one_key_fail_the_poll_and_record_nothing(
        world, monkeypatch):
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item("/job/R-1", title="Cellar Hand"),
        _item("/job/R-1", title="Taster"),
        _item("/job/R-1", title="Bottler"),
    ])
    assert row["outcome"] == "error", (
        f"three openings under one key were recorded as {row['outcome']!r}")
    assert row["http_status"] is None, "a guard refusal is not an HTTP answer"
    assert "3 postings share 1 key" in row["error"], row["error"]
    assert "'/job/R-1'" in row["error"]
    assert created == 0
    assert report["closed"] == 0

    body = render.render_text(report)
    lines = body.splitlines()
    failed = lines.index("  FAILED  Bottega (stub)")
    assert "3 postings share 1 key" in lines[failed + 1], lines[failed:failed + 3]
    assert "EMPTY" not in body


def test_exact_duplicates_are_still_one_posting_and_an_ok_poll(world, monkeypatch):
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item("/job/R-1"), _item("/job/R-1"), _item("/job/R-2", title="Taster")])
    assert (row["outcome"], row["error"]) == ("ok", None), dict(row)
    assert created == 2
    assert report["closed"] == 1, "a clean poll still closes what has gone"


@pytest.mark.parametrize("key", ["", "   ", None], ids=["empty", "blank", "none"])
def test_an_empty_key_fails_the_poll(world, monkeypatch, key):
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item(key, title="Cellar Hand"), _item("/job/R-2", title="Taster")])
    assert row["outcome"] == "error", (
        f"a posting with key {key!r} was recorded as {row['outcome']!r}")
    assert "1 posting came with an empty key" in row["error"], row["error"]
    assert created == 0
    assert report["closed"] == 0


@pytest.mark.parametrize("second", [
    pytest.param(dict(location="Nowhere South"), id="location"),
    pytest.param(dict(url="https://bottega.invalid/other"), id="url"),
])
def test_one_key_on_one_title_with_another_location_or_url_fails_the_poll(
        world, monkeypatch, second):
    """Same key, same title: two openings of one job in two places are still two
    openings, and merged they would leave one of the places unrecorded."""
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item("/job/R-1", title="Cellar Hand"),
        _item("/job/R-1", **{"title": "Cellar Hand", **second})])
    assert row["outcome"] == "error", (
        f"one key over a different {next(iter(second))} was {row['outcome']!r}")
    assert "2 postings share 1 key" in row["error"], row["error"]
    assert created == 0


def test_keys_are_compared_as_the_database_stores_them(world, monkeypatch):
    """`platform_key` is a TEXT column: 5 and "5" are one key there, so here too."""
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item(5, title="Cellar Hand"), _item("5", title="Taster")])
    assert row["outcome"] == "error", (
        f"5 and '5' with different titles were {row['outcome']!r}")
    assert "2 postings share 1 key" in row["error"], row["error"]


def test_an_int_key_matches_the_same_key_already_recorded_as_text(world,
                                                                   monkeypatch):
    _run(world, monkeypatch, lambda: [_item("5", title="Cellar Hand")])
    # Untitled now, and keyed 5 rather than "5": reconcile rule 1 still finds it,
    # because SQLite compares the int with the TEXT column as "5".
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item(5, title="")])
    assert (row["outcome"], row["error"]) == ("ok", None), dict(row)
    assert created == 0


# --- R2: nothing the run can place ------------------------------------------------


def test_a_poll_of_only_untitled_unknown_postings_fails_and_closes_nothing(
        world, monkeypatch):
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item("/job/R-1", title=""), _item("/job/R-2", title="")])
    assert row["outcome"] == "error", (
        f"a poll nothing of which could be placed was {row['outcome']!r}, and "
        f"closed {report['closed']}")
    assert "none of the 2 postings returned can be placed" in row["error"]
    assert created == 0
    assert report["closed"] == 0
    assert world[0].execute("SELECT closed_run FROM posting WHERE id=900"
                            ).fetchone()[0] is None


def test_a_whitespace_title_is_a_title_to_r2_because_it_is_one_to_reconcile(
        world, monkeypatch):
    # reconcile tests `if not item.title`, unstripped: " " is truthy, so it creates
    # a posting titled " ". R2 has to agree, or it would refuse a poll reconcile
    # would record. (Whether " " should be a title is reconcile's question.)
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item("/job/R-1", title=" "), _item("/job/R-2", title=" ", location="Else")])
    assert (row["outcome"], row["error"]) == ("ok", None), dict(row)
    assert created == 2


def test_untitled_postings_whose_keys_are_known_are_an_ok_poll(world, monkeypatch):
    _run(world, monkeypatch, lambda: [_item("/job/R-1"), _item("/job/R-2")])
    # The same keys again, now with nothing but the key: reconcile rule 1 places them.
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item("/job/R-1", title=""), _item("/job/R-2", title="", resighting=True)])
    assert (row["outcome"], row["error"]) == ("ok", None), dict(row)
    assert created == 0


def test_a_recorded_poll_the_guard_refuses_keeps_the_adapters_output(
        world, monkeypatch, tmp_path, capsys):
    """The capture of a refused poll is what a later repair is proven on, so its
    `result` is the adapter's own output - the two items, no error - and the
    refusal sits beside it in `guard`. Replayed, it is `identical`; replayed with
    --guard, the runner's verdict is computed again and still refuses."""
    conn, cfg = world
    monkeypatch.setitem(run_mod.ADAPTERS, "stub", _stub(lambda: [
        _item("/job/R-1", title="Cellar Hand"), _item("/job/R-1", title="Taster")]))
    directory = tmp_path / "captures"
    recorder = capture.Recorder(directory)
    run_id = run_mod.start_run(conn, "test", False)
    report = run_mod.execute_in(conn, cfg, run_id, recorder=recorder)
    assert report["polls"][0]["outcome"] == "error"

    [path] = recorder.written
    document = json.loads(path.read_text(encoding="utf-8"))
    assert [i["title"] for i in document["result"]["items"]] == ["Cellar Hand",
                                                                 "Taster"]
    assert document["result"]["error"] is None, document["result"]["error"]
    refusal = document["guard"]
    assert refusal["type"] == "AdapterError" and refusal["http_status"] is None
    assert "2 postings share 1 key" in refusal["message"]

    # The stub is still registered, so replay runs the same "adapter" again.
    assert cli_mod.main(["replay", str(directory)]) == 0
    assert ": identical" in capsys.readouterr().out
    assert cli_mod.main(["replay", str(directory), "--guard"]) == 1
    assert "guard: would fail: 2 postings share 1 key" in capsys.readouterr().out


def test_a_recorded_poll_the_adapter_fails_keeps_the_adapters_error(
        world, monkeypatch, tmp_path):
    """The other path through the same `except`: the adapter raised, so there are no
    items, the error is the adapter's own, and the guard never ran."""
    from vedetta.adapters.base import AdapterError

    class _Failing(_stub(lambda: [])):
        def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
            self.notes.append("asked twice")
            raise AdapterError("HTTP 503", http_status=503)

    conn, cfg = world
    monkeypatch.setitem(run_mod.ADAPTERS, "stub", _Failing)
    recorder = capture.Recorder(tmp_path / "captures")
    run_id = run_mod.start_run(conn, "test", False)
    run_mod.execute_in(conn, cfg, run_id, recorder=recorder)
    [path] = recorder.written
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["result"]["items"] == []
    assert document["result"]["error"] == {"type": "AdapterError",
                                           "message": "HTTP 503", "http_status": 503}
    assert document["result"]["notes"] == ["asked twice"]
    assert document["guard"] is None


def test_a_capture_without_a_guard_field_still_replays(tmp_path):
    """Captures written before the `guard` field existed load as they did."""
    directory = tmp_path / "captures"
    _capture(directory, [{"id": 1, "title": "Cellar Hand"}])
    [path] = directory.glob(f"*{capture.CAPTURE_SUFFIX}")
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document.pop("guard") is None
    path.write_text(json.dumps(document), encoding="utf-8")
    [outcome] = capture.replay(directory, guard=boundary.check)
    assert (outcome.status, outcome.guard) == ("identical", "passes"), outcome


def test_a_guard_that_breaks_ends_its_verdict_not_the_replay(tmp_path):
    directory = tmp_path / "captures"
    _capture(directory, [{"id": 1, "title": "Cellar Hand"}])

    def broken(items, known_keys):
        raise KeyError("boom")

    [outcome] = capture.replay(directory, guard=broken)
    assert outcome.status == "identical"
    assert outcome.guard == "could not be evaluated: KeyError"
    assert outcome.guard_trips is True


# --- the guard never touches what it lets through ---------------------------------


def test_when_the_guard_passes_poll_returns_fetchs_items_unchanged(world, monkeypatch):
    conn, _ = world
    stub = _stub(lambda: [_item("/job/R-1"), _item("/job/R-1"),
                          _item("/job/R-9", title=""),
                          _item("/job/R-3", resighting=True), _item("/job/R-2")])
    monkeypatch.setitem(run_mod.ADAPTERS, "stub", stub)
    source = run_mod.verified_sources(conn)[0]
    run_id = run_mod.start_run(conn, "test", False)

    outcome, items, _note = run_mod.poll(conn, run_id, source)

    assert outcome == "ok"
    assert [id(i) for i in items] == [id(i) for i in stub.returned], (
        "the guard changed the list it was given")
    assert len(items) == 5


# --- replay --guard ------------------------------------------------------------------

GH_SOURCE = {"id": 4, "platform": "greenhouse", "identifier": "bottega",
             "employer_name": "Bottega",
             "endpoint": "https://bottega.invalid/v1/boards/bottega/jobs"}


def _capture(directory, jobs):
    """One Greenhouse poll, recorded against an invented board."""
    board = httpx.MockTransport(lambda request: httpx.Response(200, json={"jobs": jobs}))
    recorder = capture.Recorder(directory, inner=board)
    adapter = GreenhouseAdapter()
    transport = recorder.attach(adapter)
    items = adapter.fetch(dict(GH_SOURCE), known_keys=set())
    recorder.write(1, GH_SOURCE, set(), None, "2026-12-08", transport, items,
                   adapter, None)


@pytest.mark.parametrize("jobs, verdict, code", [
    pytest.param([{"id": 1, "title": "Cellar Hand"}, {"id": 1, "title": "Taster"}],
                 "guard: would fail: 2 postings share 1 key", 1, id="collision"),
    pytest.param([{"id": 1, "title": "Cellar Hand"}, {"id": 2, "title": "Taster"}],
                 "guard: passes", 0, id="clean"),
])
def test_replay_with_guard_says_what_the_runner_would_do(tmp_path, capsys, jobs,
                                                         verdict, code):
    directory = tmp_path / "captures"
    _capture(directory, jobs)

    assert cli_mod.main(["replay", str(directory), "--guard"]) == code
    out = capsys.readouterr().out
    assert ": identical" in out, out
    assert verdict in out, out

    # Without --guard: no verdict, and the exit code is replay's alone.
    assert cli_mod.main(["replay", str(directory)]) == 0
    assert "guard:" not in capsys.readouterr().out


# --- R3: key continuity ------------------------------------------------------------
#
# Each case first records an ok poll of two openings under keys A and B, so the source
# has keys on record; that poll also closes the fixture's posting 900, which is why
# the closures counted below are A's and B's alone.

OLD = ["/job/A", "/job/B"]


def _recorded(world, monkeypatch, keys=OLD):
    run_id, report, row, created = _run(world, monkeypatch, lambda: [
        _item(key, title=f"Old {key}") for key in keys])
    assert (row["outcome"], created) == ("ok", len(keys)), (dict(row), created)
    return run_id


def _new(*keys):
    return lambda: [_item(key, title=f"New {key}") for key in keys]


def _note(world, run_id):
    return world[0].execute("SELECT note FROM source_poll WHERE run_id=?",
                            (run_id,)).fetchone()[0]


def _open(world, keys):
    """How many of the postings first recorded under `keys` are still open."""
    marks = ",".join("?" * len(keys))
    return world[0].execute(
        f"SELECT count(DISTINCT p.id) FROM posting p JOIN sighting s "
        f"ON s.posting_id = p.id WHERE s.platform_key IN ({marks}) "
        f"AND p.closed_run IS NULL", list(keys)).fetchone()[0]


R3_NOTE = (
    "none of the 2 keys this poll returned is among the 2 this source has on record"
    " - the platform may have changed how it identifies an opening. The postings were"
    " recorded, an unchanged title and location joining its earlier record; nothing"
    " of this employer was closed on this poll, and the next poll is compared with"
    " these keys")


def test_no_overlap_at_the_floor_is_a_note_and_a_partial_poll(world, monkeypatch):
    assert boundary.KEY_CHANGE_FLOOR == 2
    _recorded(world, monkeypatch)
    run_id, report, row, created = _run(world, monkeypatch, _new("/job/C", "/job/D"))
    assert (row["outcome"], row["error"]) == ("partial", None), dict(row)
    assert _note(world, run_id) == R3_NOTE
    assert report["polls"][-1]["note"] == R3_NOTE
    # Not an error: the items are recorded, which is what keeps it from recurring.
    assert created == 2
    keys = {r[0] for r in world[0].execute(
        "SELECT platform_key FROM sighting WHERE run_id=?", (run_id,))}
    assert keys == {"/job/C", "/job/D"}


def test_the_poll_with_no_overlap_closes_nothing(world, monkeypatch):
    _recorded(world, monkeypatch)
    _run_id, report, _row, _created = _run(world, monkeypatch,
                                           _new("/job/C", "/job/D"))
    assert report["closed"] == 0, (
        f"{report['closed']} posting(s) closed on a poll whose keys all changed")
    assert _open(world, OLD) == 2


def test_no_overlap_below_the_floor_is_no_note_and_ok(world, monkeypatch):
    """A one-key turnover is how a one-posting board behaves."""
    _recorded(world, monkeypatch)
    run_id, report, row, _created = _run(world, monkeypatch, _new("/job/C"))
    assert row["outcome"] == "ok", dict(row)
    assert _note(world, run_id) is None
    assert report["closed"] == 2


@pytest.mark.parametrize("kept", [
    pytest.param(lambda: _item("/job/A", title="Old /job/A"), id="read-again"),
    pytest.param(lambda: _item("/job/A", title="", resighting=True), id="re-sighting"),
])
def test_one_key_already_recorded_is_no_note(world, monkeypatch, kept):
    _recorded(world, monkeypatch)
    run_id, report, row, _created = _run(
        world, monkeypatch, lambda: [*_new("/job/C", "/job/D")(), kept()])
    assert row["outcome"] == "ok", dict(row)
    assert _note(world, run_id) is None
    assert report["closed"] == 1, "B has gone and is closed, as on any ok poll"


def test_the_poll_after_a_recorded_key_change_is_ok_again(world, monkeypatch):
    """Two polls through `execute_in`: the change is recorded once, then the new keys
    are the known ones and the next poll is ordinary - including its closures.

    A and B are recorded on two runs, not one, so that a comparison with anything
    but the keys on record now - say, keys older than the last poll - still sees
    the change itself and shows on the poll after it."""
    _recorded(world, monkeypatch)
    _run_id, _report, row, _created = _run(world, monkeypatch, lambda: [
        _item(key, title=f"Old {key}") for key in OLD])
    assert row["outcome"] == "ok"
    _run_id, _report, row, _created = _run(world, monkeypatch,
                                           _new("/job/C", "/job/D"))
    assert row["outcome"] == "partial"

    run_id, report, row, created = _run(world, monkeypatch, _new("/job/C", "/job/D"))
    assert row["outcome"] == "ok", dict(row)
    assert _note(world, run_id) is None
    assert created == 0
    assert report["closed"] == 2, "A and B, gone since the change, close now"
    assert _open(world, OLD) == 0


def test_the_digest_shows_the_key_change_as_short_with_its_note(world, monkeypatch):
    _recorded(world, monkeypatch)
    _run_id, report, _row, _created = _run(world, monkeypatch,
                                           _new("/job/C", "/job/D"))
    body = render.render_text(report)
    lines = body.splitlines()
    short = lines.index("  SHORT   Bottega (stub)")
    assert lines[short + 1] == f"          {R3_NOTE}", lines[short:short + 3]
    assert "1 short" in body
    assert "FAILED" not in body
    assert "NOTE    Bottega" not in body


def _capture_known(directory, jobs, known):
    """One Greenhouse poll recorded against an invented board, by a source that
    already has `known` on record."""
    board = httpx.MockTransport(lambda request: httpx.Response(200, json={"jobs": jobs}))
    recorder = capture.Recorder(directory, inner=board)
    adapter = GreenhouseAdapter()
    transport = recorder.attach(adapter)
    items = adapter.fetch(dict(GH_SOURCE), known_keys=set(known))
    recorder.write(1, GH_SOURCE, set(known), None, "2026-12-08", transport, items,
                   adapter, None)


JOBS = [{"id": 1, "title": "Cellar Hand"}, {"id": 2, "title": "Taster"}]


@pytest.mark.parametrize("known, verdict, marked, code", [
    pytest.param({"7", "8"},
                 "guard: would mark the poll partial: none of the 2 keys this poll "
                 "returned is among the 2 this source has on record", 1, 1,
                 id="keys-changed"),
    pytest.param({"1", "8"}, "guard: passes", 0, 0, id="control"),
])
def test_replay_with_guard_reports_a_key_change_apart_from_a_failure(
        tmp_path, capsys, known, verdict, marked, code):
    directory = tmp_path / "captures"
    _capture_known(directory, JOBS, known)

    assert cli_mod.main(["replay", str(directory), "--guard"]) == code
    out = capsys.readouterr().out
    assert ": identical" in out, out
    assert verdict in out, out
    assert "would fail" not in out
    assert "0 of 1 source(s) would be refused by the guard" in out, out
    assert (f"{marked} of 1 source(s) would be recorded partial by the guard "
            f"(key continuity)") in out, out


def test_replay_reports_a_guard_note_on_a_poll_it_lets_through(tmp_path):
    """No rule returns a note alone yet; a verdict that does is still reported, not
    turned into a bare "passes"."""
    directory = tmp_path / "captures"
    _capture_known(directory, JOBS, ())
    [outcome] = capture.replay(
        directory, guard=lambda items, known: boundary.Verdict(notes=("said",)))
    assert (outcome.guard, outcome.guard_trips, outcome.guard_marks) == (
        "passes, with a note: said", False, False)


def test_the_floor_counts_distinct_keys_not_items(world, monkeypatch):
    """One new key listed twice is one key: below the floor, an ordinary poll."""
    _recorded(world, monkeypatch)
    run_id, report, row, created = _run(world, monkeypatch, _new("/job/C", "/job/C"))
    assert row["outcome"] == "ok", dict(row)
    assert _note(world, run_id) is None
    assert created == 1
    assert report["closed"] == 2, "A and B have gone and are closed"


def test_r3_compares_keys_as_text(world, monkeypatch):
    """An int 5 is the key "5" already on record: overlap, so no key change."""
    _recorded(world, monkeypatch, keys=["5", "6"])
    run_id, report, row, _created = _run(world, monkeypatch, lambda: [
        _item(5, title="Old 5"), _item("7", title="New 7")])
    assert row["outcome"] == "ok", dict(row)
    assert _note(world, run_id) is None
    assert report["closed"] == 1, "6 has gone and is closed"


# --- R4: field drift -----------------------------------------------------------------
#
# The constants are set small here (a history of 3, at least 2 fresh postings), so a
# history is three postings recorded by one earlier run. Every drift poll below also
# carries a re-sighting of a recorded key: overlap, so R3 stays out of it, except in
# the one test that puts the two together on purpose.

BODY = "Pour, taste, bottle."


def _small(monkeypatch, history=3, min_fresh=2):
    """Both constants, always set by the test: what a test means must not move when
    the module's calibrated values do."""
    monkeypatch.setattr(boundary, "DRIFT_HISTORY", history)
    monkeypatch.setattr(boundary, "DRIFT_MIN_FRESH", min_fresh)


def _posting(key, title=None, location="Nowhere", body=BODY, text=None,
             published_at=None):
    """A posting as the Greenhouse-shaped adapters build it: the text is title,
    location and body joined with " \\n"."""
    title = title if title is not None else f"Old {key}"
    if text is None:
        text = " \n".join(filter(None, [title, location, body]))
    return RawPosting(platform_key=key, title=title, location=location,
                      url=f"https://bottega.invalid{key}", text=text,
                      published_at=published_at)


HISTORY = ["/job/A", "/job/B", "/job/C"]


def _history(world, monkeypatch, without_location=()):
    _run_id, _report, row, created = _run(world, monkeypatch, lambda: [
        _posting(key, location=None if key in without_location else "Nowhere")
        for key in HISTORY])
    assert (row["outcome"], created) == ("ok", 3), (dict(row), created)


def _drift_poll(*fresh, keep="/job/A"):
    """The fresh postings, and a re-sighting of a recorded key."""
    def factory():
        kept = [_item(keep, title="", resighting=True)] if keep else []
        return [*fresh, *kept]
    return factory


def _no_location(key):
    return _posting(key, title=f"New {key}", location=None)


LOCATION_NOTE = (
    "all 2 new postings in this poll came without a location, though each of the last"
    " 3 postings first recorded from this source had it - the platform may have"
    " stopped sending it, or moved it; the postings were recorded as they came")


def test_r4_a_history_all_with_a_location_and_fresh_postings_without_is_a_note(
        world, monkeypatch):
    _small(monkeypatch)
    _history(world, monkeypatch)
    run_id, report, row, created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D"), _no_location("/job/E")))
    assert _note(world, run_id) == LOCATION_NOTE
    assert report["polls"][-1]["note"] == LOCATION_NOTE
    assert created == 2


def test_r4_never_changes_the_outcome_or_the_closures(world, monkeypatch):
    _small(monkeypatch)
    _history(world, monkeypatch)
    _run_id, report, row, _created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D"), _no_location("/job/E")))
    assert (row["outcome"], row["error"]) == ("ok", None), dict(row)
    assert report["closed"] == 2, "B and C have gone and are closed, note or not"


def test_r4_one_earlier_posting_without_a_location_is_no_note(world, monkeypatch):
    _small(monkeypatch)
    _history(world, monkeypatch, without_location={"/job/B"})
    run_id, _report, row, _created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D"), _no_location("/job/E")))
    assert row["outcome"] == "ok"
    assert _note(world, run_id) is None


def test_r4_one_fresh_posting_fewer_than_the_minimum_is_no_note(world, monkeypatch):
    # A minimum above 1, set here: at the calibrated minimum of 1 there is no M-1.
    _small(monkeypatch, history=3, min_fresh=2)
    _history(world, monkeypatch)
    run_id, _report, row, _created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D")))
    assert row["outcome"] == "ok"
    assert _note(world, run_id) is None


def test_r4_a_history_shorter_than_drift_history_is_no_note(world, monkeypatch):
    """"Every one of the last N" needs N: two postings on record are not three."""
    _small(monkeypatch, history=3, min_fresh=2)
    _run(world, monkeypatch, lambda: [_posting("/job/A"), _posting("/job/B")])
    run_id, _report, _row, _created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D"), _no_location("/job/E")))
    assert _note(world, run_id) is None


def test_r4_history_is_only_postings_first_recorded_from_this_source(
        world, monkeypatch):
    """A posting another source created, attached here later by reconcile rule 2,
    says nothing about what this source sends - though it is this source's newest
    sighting of a posting."""
    _small(monkeypatch)
    conn, cfg = world
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, enabled, "
                 "verified_on) VALUES (2, 1, 'stub2', 'bottega-2', 1, '2026-01-01')")
    conn.commit()
    shared = dict(title="Shared Post", location=None, body=None)
    other = _stub(lambda: [_posting("/p/1", **shared)])
    monkeypatch.setitem(run_mod.ADAPTERS, "stub2", other)

    def run(factory):
        monkeypatch.setitem(run_mod.ADAPTERS, "stub", _stub(factory))
        run_id = run_mod.start_run(conn, "test", False)
        run_mod.execute_in(conn, cfg, run_id)
        return run_id

    run(lambda: [_posting(key) for key in HISTORY])
    # Attached by rule 2 to the posting source 2 created: same title and location.
    run(lambda: [*(_posting(key) for key in HISTORY),
                 _posting("/job/P", **shared)])
    first_here = conn.execute(
        "SELECT count(*) FROM sighting WHERE source_id=1 AND platform_key='/job/P'"
    ).fetchone()[0]
    assert first_here == 1, "the shared posting was not attached to this source"

    run_id = run(_drift_poll(_no_location("/job/D"), _no_location("/job/E")))
    note = conn.execute("SELECT note FROM source_poll WHERE run_id=? AND source_id=1",
                        (run_id,)).fetchone()[0]
    assert note == LOCATION_NOTE


def test_r4_body_drift_caught_through_whitespace(world, monkeypatch):
    """Greenhouse-shaped: no body, so the text is title and location joined with
    " \\n" - and the title has its own doubled space. Collapsed, it is the bare join."""
    _small(monkeypatch)
    _history(world, monkeypatch)

    def bare(key):
        return _posting(key, title=f"New  {key}", body=None)

    run_id, _report, row, _created = _run(world, monkeypatch, _drift_poll(
        bare("/job/D"), bare("/job/E")))
    assert row["outcome"] == "ok"
    assert _note(world, run_id) == (
        "all 2 new postings in this poll came without an advert body, though each of"
        " the last 3 postings first recorded from this source had it - the platform"
        " may have stopped sending it, or moved it; the postings were recorded as"
        " they came")


def test_r4_body_drift_is_not_caught_on_a_smartrecruiters_shaped_item(
        world, monkeypatch):
    """Pins the blind spot: SmartRecruiters puts its labels into the text, so a
    posting without a body is still more than its title and location. A change that
    makes this fire must be deliberate."""
    _small(monkeypatch)
    _history(world, monkeypatch)

    def labelled(key):
        return _posting(key, title=f"New {key}", body="Full-time, Cellar")

    run_id, _report, _row, _created = _run(world, monkeypatch, _drift_poll(
        labelled("/job/D"), labelled("/job/E")))
    assert _note(world, run_id) is None


def test_r4_one_note_names_every_drifted_field(world, monkeypatch):
    _small(monkeypatch)
    _history(world, monkeypatch)

    def stripped(key):
        return RawPosting(platform_key=key, title=f"New {key}", text=f"New {key}")

    run_id, _report, _row, _created = _run(world, monkeypatch, _drift_poll(
        stripped("/job/D"), stripped("/job/E")))
    assert _note(world, run_id) == (
        "all 2 new postings in this poll came without a location, a url and an advert"
        " body, though each of the last 3 postings first recorded from this source had"
        " them - the platform may have stopped sending them, or moved them; the"
        " postings were recorded as they came")


def test_r4_on_a_key_change_poll_both_notes_are_said(world, monkeypatch):
    _small(monkeypatch)
    _history(world, monkeypatch)
    run_id, _report, row, _created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D"), _no_location("/job/E"), keep=None))
    assert row["outcome"] == "partial", "R3's flag, untouched by R4"
    note = _note(world, run_id)
    assert note.startswith("none of the 2 keys this poll returned is among the 3"), note
    assert note.endswith(f"these keys; {LOCATION_NOTE}"), note


def test_r4_the_digest_shows_a_note_not_short(world, monkeypatch):
    _small(monkeypatch)
    _history(world, monkeypatch)
    _run_id, report, _row, _created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/D"), _no_location("/job/E")))
    body = render.render_text(report)
    lines = body.splitlines()
    note = lines.index("  NOTE    Bottega (stub)")
    assert lines[note + 1] == f"          {LOCATION_NOTE}", lines[note:note + 3]
    assert "SHORT" not in body
    assert "FAILED" not in body


def test_r4_reads_history_once_and_only_past_r1_and_r2():
    reads = []

    def history():
        reads.append(1)
        return []

    with pytest.raises(boundary.AdapterError):
        boundary.check([_item("/job/R-1", title="Cellar Hand"),
                        _item("/job/R-1", title="Taster")], set(), history=history)
    with pytest.raises(boundary.AdapterError):
        boundary.check([_item("/job/R-1", title="")], set(), history=history)
    assert reads == [], "history was read for a poll the guard refuses"
    boundary.check([_item("/job/R-1")], set(), history=history)
    assert reads == [1]


def test_replay_with_guard_says_r4_is_not_evaluated_and_counts_nothing(
        tmp_path, capsys):
    directory = tmp_path / "captures"
    _capture_known(directory, JOBS, ())
    line = ("    guard: field drift (R4) not evaluated - it reads this source's "
            "history, and a replay has no database")

    assert cli_mod.main(["replay", str(directory), "--guard"]) == 0
    out = capsys.readouterr().out
    assert line in out.splitlines(), out
    assert "    guard: passes" in out.splitlines(), out
    assert "0 of 1 source(s) would be refused by the guard" in out
    assert "0 of 1 source(s) would be recorded partial by the guard" in out

    assert cli_mod.main(["replay", str(directory)]) == 0
    assert "not evaluated" not in capsys.readouterr().out


FIVE = ["/job/A", "/job/B", "/job/C", "/job/D", "/job/E"]


def _five(world, monkeypatch, **fields):
    _run_id, _report, row, created = _run(world, monkeypatch, lambda: [
        _posting(key, **fields) for key in FIVE])
    assert (row["outcome"], created) == ("ok", 5), (dict(row), created)


def test_r4_a_title_fallback_row_is_not_body_history(world, monkeypatch):
    """A posting stored under `title-fallback` came with no text at all; it says
    nothing about whether this source sends a body, so it is not in the body's
    history - even when it is the newest posting."""
    _small(monkeypatch, history=5, min_fresh=1)
    _five(world, monkeypatch)
    # No location: its stored text is then the title alone, exactly the bare join,
    # so were it read as history it would say "no body". With a location it would
    # read as a body - title-fallback stores the title only - and prove nothing.
    _run(world, monkeypatch, lambda: [_posting("/job/F", location=None, text="")])
    stored = world[0].execute(
        "SELECT t.origin FROM posting_text t JOIN sighting s ON s.posting_id = "
        "t.posting_id WHERE s.platform_key = '/job/F'").fetchone()[0]
    assert stored == "title-fallback"

    run_id, _report, _row, _created = _run(world, monkeypatch, _drift_poll(
        _posting("/job/G", title="New /job/G", body=None)))
    assert _note(world, run_id) == (
        "the new posting in this poll came without an advert body, though each of"
        " the last 5 postings first recorded from this source had it - the platform"
        " may have stopped sending it, or moved it; the postings were recorded as"
        " they came")


def test_r4_an_item_under_a_known_key_is_not_fresh(world, monkeypatch):
    """Greenhouse and Ashby emit a posting already recorded in full, not as a
    re-sighting. Its location says nothing about the new posting beside it."""
    _small(monkeypatch, history=5, min_fresh=1)
    _five(world, monkeypatch)
    run_id, _report, row, _created = _run(world, monkeypatch, lambda: [
        _posting("/job/A"), _no_location("/job/F")])
    assert row["outcome"] == "ok"
    assert _note(world, run_id) == (
        "the new posting in this poll came without a location, though each of the"
        " last 5 postings first recorded from this source had it - the platform may"
        " have stopped sending it, or moved it; the postings were recorded as they"
        " came")


def test_r4_a_missing_publication_date_is_named(world, monkeypatch):
    _small(monkeypatch, history=5, min_fresh=1)
    _five(world, monkeypatch, published_at="2026-12-01")
    run_id, _report, _row, _created = _run(world, monkeypatch, _drift_poll(
        _posting("/job/F", title="New /job/F")))
    assert _note(world, run_id) == (
        "the new posting in this poll came without a publication date, though each"
        " of the last 5 postings first recorded from this source had it - the"
        " platform may have stopped sending it, or moved it; the postings were"
        " recorded as they came")


# A database error while reading history and any other exception are treated apart
# on purpose. R4 can only add a note, so a history it cannot read costs that note and
# nothing else: the poll is recorded as it is, and says R4 was not evaluated. Any
# other exception is a fault in the code, and hiding it behind a note would turn a
# bug into a silence; it fails the poll, as an unexpected exception always has.

def _history_fails(monkeypatch, exc):
    def broken(conn, source_id, n=None):
        raise exc
    monkeypatch.setattr(boundary, "read_history", broken)


def test_r4_a_database_error_reading_history_costs_only_the_note(world, monkeypatch):
    _small(monkeypatch, history=5, min_fresh=1)
    _five(world, monkeypatch)
    _history_fails(monkeypatch, sqlite3.OperationalError(
        "unable to open C:/private/where.db"))
    run_id, report, row, created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/F")))
    assert (row["outcome"], row["error"]) == ("ok", None), dict(row)
    assert created == 1
    note = _note(world, run_id)
    assert note == ("field drift (R4) not evaluated: reading this source's history "
                    "failed (OperationalError); the postings were recorded as they "
                    "came"), note
    assert "where.db" not in note
    assert report["closed"] == 4, "B to E have gone and are closed, as on any ok poll"


def test_r4_any_other_error_reading_history_still_fails_the_poll(world, monkeypatch):
    _small(monkeypatch, history=5, min_fresh=1)
    _five(world, monkeypatch)
    _history_fails(monkeypatch, ValueError("a bug"))
    _run_id, report, row, created = _run(world, monkeypatch, _drift_poll(
        _no_location("/job/F")))
    assert row["outcome"] == "error", dict(row)
    assert row["error"].startswith("ValueError"), row["error"]
    assert created == 0
    assert report["closed"] == 0
