"""A failed first poll is not seeding, and a run that had one is mailed.

Seeding exists so the first digest is not a flood of old postings: a source's first
poll that ANSWERS records what the board already holds, silently, and a run in which
every source did that sends nothing. The run-level decision used to be taken before
the polls, from whether each source had ever recorded a posting - so a source whose
first poll failed counted as seeded. A new installation whose every first poll failed
(a wrong identifier, a board that does not exist) was then a "seeding run" on every
run: nothing sent, "(every source was seeded on this run: nothing sent, by design)"
printed, and under the scheduler nobody told, for ever, since a failed poll records
nothing and the source stays seeding.

What these tests hold down, through a real run and the shared dispatch:

* every source failing on its first poll: the digest goes out, with the failures,
  and again on the next such run;
* one source seeding and one failing: the digest goes out with the failure, and the
  seeded postings are not mailed as new;
* the same run made without a digest (`vedetta run --stdout`) is still filed as
  seeded, and rebuilt with its postings as seeded rather than new;
* a first poll that answered with nothing seeded nothing either: mailed;
* nor did one whose every item had no usable title: mailed, and still seeding;
* every source seeding: nothing sent, as before;
* the same run started from the interface, whose run row is created before the
  sources are read: filed as seeded all the same;
* a source whose first poll failed seeds silently when it first answers;
* a later run of sources that have seeded is mailed even when it has nothing new;
* a forced seeding run (`vedetta run --seed`) with a failing source is mailed, and
  what it first saw stays out of it as seeded.

Every employer here is invented.
"""
from __future__ import annotations

import pytest

from vedetta import boundary
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import progress as progress_mod
from vedetta import run as run_mod
from vedetta.adapters.base import AdapterError, RawPosting
from vedetta.digest import dispatch, outbox, rebuild, status

SKIPPED = "every source was seeded on this run: nothing sent, by design"


class _Failing:
    """A board that does not exist: the first poll of a wrong identifier."""

    def __init__(self):
        self.notes = []
        self.incomplete = False

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        raise AdapterError(f"HTTP 404: no board '{source['identifier']}'",
                           http_status=404)


class _Answering(_Failing):
    """A board with two postings, keyed by the source so no two sources share one."""

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return [RawPosting(platform_key=f"{source['identifier']}-{n}",
                           title=f"{title} at {source['identifier']}",
                           location="Dublin, Ireland")
                for n, title in enumerate(("Site Reliability Engineer",
                                           "Platform Engineer"), 1)]


class _AnsweringMore(_Answering):
    """The same board a day later, with one posting more."""

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return super().fetch(source) + [
            RawPosting(platform_key=f"{source['identifier']}-3",
                       title=f"Data Engineer at {source['identifier']}",
                       location="Dublin, Ireland")]


class _Untitled(_Failing):
    """A board that answers, but with no item that has a title: nothing can be made
    of them, so nothing is recorded."""

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return [RawPosting(platform_key=f"{source['identifier']}-{n}", title="",
                           location="Dublin, Ireland")
                for n in (1, 2)]


class _Empty(_Failing):
    """A board that answers with nothing: empty, or a wrong identifier on a platform
    that answers an unknown board with an empty listing."""

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return []


@pytest.fixture()
def setup(tmp_path, offline_config):
    """Two verified sources on two invented platforms, the adapters set per test.

    The offline configuration's transport is the host's, so a digest that goes out
    is a file in the outbox: what was sent is read back from there."""
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(cfg.db_path)
    conn.execute("INSERT INTO employer (id, key, display_name) "
                 "VALUES (1, 'example-corp', 'Example Corp')")
    conn.execute("INSERT INTO employer (id, key, display_name) "
                 "VALUES (2, 'sample-ltd', 'Sample Ltd')")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                 "verified_on) VALUES (1, 1, 'first', 'examplecorp', '2026-12-22')")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                 "verified_on) VALUES (2, 2, 'second', 'sampleltd', '2026-12-22')")
    conn.commit()
    yield cfg, conn
    conn.close()


def _adapters(monkeypatch, first, second):
    monkeypatch.setitem(run_mod.ADAPTERS, "first", first)
    monkeypatch.setitem(run_mod.ADAPTERS, "second", second)


def _run(cfg, conn):
    """One scheduled run and its digest, as `vedetta run` does them."""
    report = run_mod.execute(conn, cfg, trigger="schedule")
    return report, dispatch.dispatch(conn, cfg, report)


def _mailed(cfg, run_id):
    """The digest the outbox holds for this run, or None."""
    for waiting in outbox.pending(cfg.db_path):
        if waiting.run_id == run_id:
            return waiting
    return None


def _lines(body: str) -> list[str]:
    """Whole lines, stripped: asserted on whole, never as substrings."""
    return [line.strip() for line in body.splitlines()]


def _section(lines: list[str], heading: str) -> list[str]:
    """The stripped lines under the heading that starts with `heading`, up to the next
    heading (a line over a rule); the NEW list's lower-ranked group is part of it."""
    starts = [i for i, line in enumerate(lines) if line.startswith(heading)]
    if not starts:
        return []
    out = []
    for i in range(starts[0] + 2, len(lines)):
        following = lines[i + 1] if i + 1 < len(lines) else None
        if following == "-" * 62 and lines[i] != "Lower ranked - shown, not hidden":
            break
        out.append(lines[i])
    while out and not out[-1]:
        out.pop()
    return out


def _seeding_flag(conn, run_id) -> int:
    return conn.execute("SELECT seeding FROM run WHERE id=?", (run_id,)).fetchone()[0]


def _state(cfg, conn, run_id) -> str:
    """The run's digest state, as `vedetta digest --list` prints it."""
    queued = status.queued_runs(cfg.db_path)
    for row in status.finished_runs(conn):
        if row["id"] == run_id:
            return status.classify(row, queued)
    raise AssertionError(f"run {run_id} is not finished")


def test_every_source_failing_on_its_first_poll_is_mailed(setup, monkeypatch):
    """The defect: two first polls, both failed, and nothing was sent."""
    cfg, conn = setup
    _adapters(monkeypatch, _Failing, _Failing)
    report, outcome = _run(cfg, conn)

    assert outcome.action == "queued", outcome.detail
    assert outcome.detail != SKIPPED
    mailed = _mailed(cfg, report["run_id"])
    assert mailed is not None
    lines = _lines(mailed.body)
    assert "FAILED  Example Corp (first)" in lines
    assert "HTTP 404: no board 'examplecorp'" in lines
    assert "FAILED  Sample Ltd (second)" in lines
    assert "HTTP 404: no board 'sampleltd'" in lines
    assert "2 sources failing" in mailed.subject
    # Only the decision to send changed. The stored flag still says what it always
    # said - every source was seeding when the run started - and `digest --list`
    # files the run by its digest, which is queued.
    assert report["seeding"] is False
    assert _seeding_flag(conn, report["run_id"]) == 1
    assert _state(cfg, conn, report["run_id"]) == status.QUEUED


def test_and_again_on_the_next_run(setup, monkeypatch):
    """The failure is mailed every run it lasts, and the sources stay unseeded."""
    cfg, conn = setup
    _adapters(monkeypatch, _Failing, _Failing)
    first, _ = _run(cfg, conn)
    second, outcome = _run(cfg, conn)

    assert outcome.action == "queued", outcome.detail
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [
        first["run_id"], second["run_id"]]
    assert "FAILED  Example Corp (first)" in _lines(
        _mailed(cfg, second["run_id"]).body)
    assert run_mod.is_seeding_source(conn, 1) and run_mod.is_seeding_source(conn, 2)


def test_one_source_seeding_and_one_failing_is_mailed_without_the_seeded(setup,
                                                                       monkeypatch):
    """The choice the old docs left open: some seed, some fail. Sent, because the
    failure must be seen - and the seeded back catalogue is still not news."""
    cfg, conn = setup
    _adapters(monkeypatch, _Failing, _Answering)
    report, outcome = _run(cfg, conn)

    assert outcome.action == "queued", outcome.detail
    assert report["new"] == [] and report["excluded"] == []
    assert sorted(p["title"] for p in report["seeded"]) == [
        "Platform Engineer at sampleltd", "Site Reliability Engineer at sampleltd"]
    body = _mailed(cfg, report["run_id"]).body
    lines = _lines(body)
    assert "FAILED  Example Corp (first)" in lines
    assert "HTTP 404: no board 'examplecorp'" in lines
    assert "NEW AND WORKABLE (0)" in lines
    assert "SEEDED 2 existing postings from 1 newly" in lines
    # Named once, in the block of seeded postings that pass the rules, never as news.
    assert "SEEDED AND WORKABLE (2)" in lines
    block = _section(lines, "SEEDED AND WORKABLE")
    new = _section(lines, "NEW AND WORKABLE")
    for title in ("Site Reliability Engineer at sampleltd",
                  "Platform Engineer at sampleltd"):
        assert any(title in line for line in block), title
        assert not any(title in line for line in new), "a seeded posting was mailed as new"
    assert body.count("at sampleltd") == 2
    assert not run_mod.is_seeding_source(conn, 2)
    assert run_mod.is_seeding_source(conn, 1)


def test_the_same_run_without_a_digest_is_filed_and_rebuilt_as_seeded(setup,
                                                                     monkeypatch):
    """`vedetta run --stdout` dispatches nothing, so the stored flag is all that is
    left of the run. Every source was seeding when it started, so everything it first
    saw is history: `digest --list` must not call it NEVER REPORTED, and a rebuild
    must not mail the back catalogue as new."""
    cfg, conn = setup
    _adapters(monkeypatch, _Failing, _Answering)
    report = run_mod.execute(conn, cfg, trigger="manual")
    run_id = report["run_id"]

    assert report["seeding"] is False       # had it been dispatched, it was mailed
    assert _seeding_flag(conn, run_id) == 1
    assert _state(cfg, conn, run_id) == status.SEEDED
    rebuilt = rebuild.report_for(conn, cfg, run_id)
    assert sorted(p["title"] for p in rebuilt["seeded"]) == [
        "Platform Engineer at sampleltd", "Site Reliability Engineer at sampleltd"]
    assert rebuilt["new"] == [] and rebuilt["excluded"] == []


def test_a_first_poll_that_recorded_nothing_is_not_seeding_either(setup, monkeypatch):
    """Not only an error: an `empty` first poll seeded nothing, and on some platforms
    it is what a wrong identifier looks like. A run of them is mailed, with the line
    that says so, rather than filed as seeded for as long as the board stays empty."""
    cfg, conn = setup
    _adapters(monkeypatch, _Empty, _Empty)
    report, outcome = _run(cfg, conn)

    assert outcome.action == "queued", outcome.detail
    lines = _lines(_mailed(cfg, report["run_id"]).body)
    assert ("EMPTY   Example Corp (first) - a board with no postings, "
            "or a wrong identifier") in lines
    assert "0 ok, 2 returned nothing, 0 failed, 2 configured" in lines
    assert run_mod.is_seeding_source(conn, 1) and run_mod.is_seeding_source(conn, 2)


@pytest.mark.parametrize("guard", ["checked", "let through"])
def test_a_first_poll_of_untitled_items_seeds_nothing(setup, monkeypatch, guard):
    """A listing with items but no usable title records nothing, so it has seeded
    nothing: the run is mailed, and both sources are still waiting to seed.

    `boundary.check` refuses such a poll before reconcile, as one none of whose items
    can be placed. Let through, the items reach reconcile, are noted as untitled, and
    the run must still count the source as having recorded nothing: the decision to
    send cannot rest on the guard alone."""
    cfg, conn = setup
    _adapters(monkeypatch, _Untitled, _Untitled)
    if guard == "let through":
        monkeypatch.setattr(run_mod.boundary, "check",
                            lambda items, keys, history=None: boundary.PASSES)
    report, outcome = _run(cfg, conn)

    assert outcome.action == "queued", outcome.detail
    assert outcome.detail != SKIPPED
    assert report["seeding"] is False
    assert report["seeded"] == [] and report["new"] == []
    assert _mailed(cfg, report["run_id"]) is not None
    assert run_mod.is_seeding_source(conn, 1) and run_mod.is_seeding_source(conn, 2)
    # Each variant took the path it names.
    expected = "error" if guard == "checked" else "ok"
    assert [p["outcome"] for p in report["polls"]] == [expected, expected]
    if guard == "let through":
        assert report["polls"][0]["note"].startswith(
            "2 new posting(s) served with no title")


def test_every_source_seeding_sends_nothing(setup, monkeypatch):
    """Unchanged: two first polls that answered are history, not news."""
    cfg, conn = setup
    _adapters(monkeypatch, _Answering, _Answering)
    report, outcome = _run(cfg, conn)

    assert outcome.action == "skipped"
    assert outcome.detail == SKIPPED
    assert outbox.pending(cfg.db_path) == []
    assert len(report["seeded"]) == 4 and report["new"] == []
    assert report["seeding"] is True
    assert _seeding_flag(conn, report["run_id"]) == 1


def test_a_seeding_run_started_from_the_interface_is_filed_as_seeded(setup,
                                                                    monkeypatch):
    """The interface creates the run row before anything is read, always with the
    flag down (`start_run(inner, "manual", False)`), so the progress page can name
    the run at once. Only the run itself, reading its sources, can set the stored
    flag: left down, `digest --list` would call this back catalogue NEVER REPORTED
    and a rebuild would mail it as new. The calls are the ones the interface makes,
    in its order."""
    cfg, conn = setup
    _adapters(monkeypatch, _Answering, _Answering)
    run_id = run_mod.start_run(conn, "manual", False)
    reporter = progress_mod.Reporter(cfg.db_path, run_id)
    report = run_mod.execute_in(conn, cfg, run_id, reporter=reporter, finish=False)
    outcome = dispatch.dispatch(conn, cfg, report)
    run_mod.finish_run(conn, run_id, "finished")

    assert outcome.action == "skipped" and outcome.detail == SKIPPED
    assert outbox.pending(cfg.db_path) == []
    assert len(report["seeded"]) == 4 and report["new"] == []
    assert _seeding_flag(conn, run_id) == 1
    assert _state(cfg, conn, run_id) == status.SEEDED


def test_a_source_that_failed_first_seeds_silently_when_it_answers(setup,
                                                                  monkeypatch):
    """A failed first poll leaves the source unseeded: its first answer is still
    recorded as history, and only the run after that is an ordinary one, mailed
    even with nothing new in it."""
    cfg, conn = setup
    _adapters(monkeypatch, _Failing, _Failing)
    failed, outcome = _run(cfg, conn)
    assert outcome.action == "queued", outcome.detail

    _adapters(monkeypatch, _Answering, _Answering)
    seeded, outcome = _run(cfg, conn)
    assert outcome.action == "skipped"
    assert len(seeded["seeded"]) == 4 and seeded["new"] == []
    assert _mailed(cfg, seeded["run_id"]) is None

    quiet, outcome = _run(cfg, conn)
    assert outcome.action == "queued", outcome.detail
    assert quiet["seeding"] is False and quiet["new"] == [] and quiet["seeded"] == []
    assert _mailed(cfg, quiet["run_id"]) is not None


def test_a_forced_seeding_run_with_a_failing_source_is_mailed(setup, monkeypatch):
    """`vedetta run --seed` records everything as history, but it is not a licence
    to say nothing: a source that fails on it is mailed, and the posting it first
    saw stays under `seeded`, out of the digest."""
    cfg, conn = setup
    _adapters(monkeypatch, _Answering, _Answering)
    _run(cfg, conn)                         # both seeded: nothing sent

    _adapters(monkeypatch, _Failing, _AnsweringMore)
    report = run_mod.execute(conn, cfg, trigger="manual", force_seed=True)
    outcome = dispatch.dispatch(conn, cfg, report)

    assert outcome.action == "queued", outcome.detail
    assert report["seeding"] is False
    assert [p["title"] for p in report["seeded"]] == ["Data Engineer at sampleltd"]
    assert report["new"] == [] and report["excluded"] == []
    body = _mailed(cfg, report["run_id"]).body
    lines = _lines(body)
    assert "FAILED  Example Corp (first)" in lines
    assert "SEEDED AND WORKABLE (1)" in lines
    assert any("Data Engineer at sampleltd" in line
               for line in _section(lines, "SEEDED AND WORKABLE"))
    new = _section(lines, "NEW AND WORKABLE")
    assert not any("Data Engineer" in line for line in new), "a seeded posting was mailed as new"
    assert body.count("Data Engineer") == 1
