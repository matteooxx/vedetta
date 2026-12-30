"""D16: a source that has not answered for many runs is not today's failure.

On 7 December 2026 three sources had gone 24 runs in a row without an `ok`, and the
digest printed each of them as FAILED in every one of those runs, beside a source that
had failed for the first time that week. The two mean different things about what to
do next. `run.silent_sources` counts the silence; the digest and the dashboard print
it apart, under a word that names no cause.

What these tests hold down, besides the rule itself:

* the edge of the threshold, from both sides, because `>=` against `>` is one
  character;
* the scan runs newest first, which only a mixed history can show - with nothing but
  errors the order is invisible;
* marking a source silent closes nothing and stops nothing: it is still polled, and
  its postings stay open (ADR-0012 - silence is no evidence of a closure).

Every employer here is invented.
"""
from __future__ import annotations

import copy
import sqlite3

import pytest

from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters.base import AdapterError, RawPosting
from vedetta.config import Config
from vedetta.digest import render

N = run_mod.SILENT_AFTER


@pytest.fixture()
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "v.db")
    connection.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (1, 'acme', 'Acme')")
    connection.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (1, 1, 'mute', 'acme', '2026-10-08')")
    connection.commit()
    yield connection
    connection.close()


def _history(conn, outcomes, source_id=1, reason="HTTP 429") -> list[int]:
    """One run per outcome, oldest first; returns the run ids."""
    runs = []
    for outcome in outcomes:
        run_id = run_mod.start_run(conn, "scheduled", False)
        conn.execute(
            "INSERT INTO source_poll (run_id, source_id, outcome, error) "
            "VALUES (?,?,?,?)",
            (run_id, source_id, outcome,
             f"{reason} in run {run_id}" if outcome == "error" else None))
        runs.append(run_id)
    conn.commit()
    return runs


def _precondition(condition: bool, message: str) -> None:
    """Not an assert, so a broken setup is never mistaken for a result."""
    if not condition:
        pytest.fail(f"precondition: {message}")


# --- the rule ------------------------------------------------------------------------

def test_the_threshold_is_the_measured_one():
    """Measured on every value from 1 to 25: 5 and 6 also take a source that answered
    six runs earlier, 7 to 24 take exactly the three that had not answered for 24, 25
    takes none. Not to be moved casually."""
    assert run_mod.SILENT_AFTER == 10


def test_exactly_at_the_threshold_is_silent(conn):
    runs = _history(conn, ["ok"] + ["error"] * N)
    found = run_mod.silent_sources(conn)
    assert [(s["source_id"], s["runs"], s["last_ok_run"]) for s in found] == [
        (1, N, runs[0])]


def test_one_short_of_the_threshold_is_not(conn):
    _history(conn, ["ok"] + ["error"] * (N - 1))
    assert run_mod.silent_sources(conn) == []


def test_the_scan_starts_from_the_newest_run(conn):
    """Old answers, recent silence: silent, counted from the newest poll back to the
    last `ok`. Read oldest first, the old `ok` would end the count at once."""
    runs = _history(conn, ["ok", "ok", "ok"] + ["error"] * (N + 2))
    found = run_mod.silent_sources(conn)
    assert [(s["runs"], s["last_ok_run"]) for s in found] == [(N + 2, runs[2])]


def test_a_source_that_answered_today_is_not_silent_however_long_before(conn):
    """The other half of the order: a long silence that has ended is over."""
    _history(conn, ["error"] * (N + 5) + ["ok"])
    assert run_mod.silent_sources(conn) == []


def test_an_ok_or_a_partial_breaks_the_count_an_empty_does_not(conn):
    """Since D27 (operator, 2026-12-08) a `partial` is an answer: a source that
    answers, even short, is not silent, so the count stops at it as at an `ok`, and
    `last_ok_run` is that run. An empty board in the stretch does not reset it - as
    before, it is counted with the errors."""
    runs = _history(conn, ["ok", "partial", "empty"] + ["error"] * (N - 1))
    found = run_mod.silent_sources(conn)
    assert [(s["runs"], s["last_ok_run"]) for s in found] == [(N, runs[1])]


def test_the_reason_is_the_most_recent_one_on_record(conn):
    runs = _history(conn, ["ok"] + ["error"] * N)
    (entry,) = run_mod.silent_sources(conn)
    assert entry["error"] == f"HTTP 429 in run {runs[-1]}"


def test_the_reason_skips_a_newer_poll_that_recorded_none(conn):
    """An `empty` or `partial` poll in the stretch has no `error`. The last reason on
    record is then the older one, not a blank."""
    runs = _history(conn, ["ok"] + ["error"] * (N - 1) + ["empty"])
    (entry,) = run_mod.silent_sources(conn)
    assert entry["error"] == f"HTTP 429 in run {runs[-2]}"


def test_a_source_that_never_answered_has_no_last_ok(conn):
    _history(conn, ["error"] * N)
    (entry,) = run_mod.silent_sources(conn)
    assert (entry["runs"], entry["last_ok_run"]) == (N, None)


def test_a_source_that_is_not_polled_any_more_is_not_reported_here(conn):
    """A disabled source is `unwatched` territory (D15), not a silent route."""
    _history(conn, ["error"] * (N + 5))
    conn.execute("UPDATE source SET enabled=0 WHERE id=1")
    conn.commit()
    assert run_mod.silent_sources(conn) == []


# --- through a real run --------------------------------------------------------------

class _Refusing:
    platform = "mute"

    def __init__(self):
        self.notes = []
        self.incomplete = False

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        raise AdapterError("HTTP 429 with no Retry-After", http_status=429)


class _Answering(_Refusing):
    platform = "clean"

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return [RawPosting(platform_key="c-1", title="Site Reliability Engineer",
                           location="Dublin, Ireland")]


def _config(tmp_path) -> Config:
    return Config(root=tmp_path, settings={},
                  rules=copy.deepcopy({"profile": {}, "rules": []}),
                  profile_doc={})


def test_the_run_counts_its_own_poll(conn, tmp_path, monkeypatch):
    """Nine silent runs behind, the tenth is this one. Computed before the polls the
    report would see nine, and the digest would still say FAILED."""
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    _history(conn, ["ok"] + ["error"] * (N - 1))
    report = run_mod.execute_in(conn, _config(tmp_path),
                                run_mod.start_run(conn, "manual", False))
    assert [(s["source_id"], s["runs"]) for s in report["silent"]] == [(1, N)]
    body = render.render_text(report)
    assert "SILENT  Acme (mute)" in _lines(body)
    assert "FAILED" not in body


def test_a_silent_source_is_still_polled_and_closes_nothing(conn, tmp_path,
                                                            monkeypatch):
    """The production case: 24 runs without an `ok`, with open postings.

    Two routes to the employer, because that is where the danger is. With a sibling
    route answering cleanly, the only thing standing between these postings and
    `close_missing` is that the silent route's error still counts as unhealthy. Teach
    the run to discount a silent source and they all close, on no evidence at all.
    """
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    monkeypatch.setitem(run_mod.ADAPTERS, "clean", _Answering)
    conn.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (2, 1, 'clean', 'acme', '2026-10-08')")
    history = _history(conn, ["ok"] + ["error"] * 23)
    for run_id in history:
        conn.execute("INSERT INTO source_poll (run_id, source_id, outcome) "
                     "VALUES (?, 2, 'ok')", (run_id,))
    for n in range(3):
        conn.execute(
            "INSERT INTO posting (employer_id, title, title_norm, first_seen_run, "
            "last_seen_run) VALUES (1, ?, ?, ?, ?)",
            (f"Role {n}", f"role {n}", history[0], history[0]))
    conn.commit()
    _precondition(conn.execute(
        "SELECT count(*) FROM posting WHERE closed_run IS NULL").fetchone()[0] == 3,
        "three open postings before the run")

    run_id = run_mod.start_run(conn, "manual", False)
    report = run_mod.execute_in(conn, _config(tmp_path), run_id)

    assert [(s["source_id"], s["runs"], s["last_ok_run"])
            for s in report["silent"]] == [(1, 24, history[0])]
    polled = conn.execute(
        "SELECT outcome FROM source_poll WHERE run_id=? AND source_id=1",
        (run_id,)).fetchone()
    assert polled is not None and polled[0] == "error", "still polled every run"
    assert report["closed"] == 0
    assert conn.execute(
        "SELECT count(*) FROM posting WHERE employer_id=1 AND closed_run IS NULL "
        "AND title LIKE 'Role %'").fetchone()[0] == 3


# --- the digest ----------------------------------------------------------------------

def _report(polls, silent=None, sources=None):
    report = {"run_id": 88, "seeding": False, "new": [], "seeded": [],
              "excluded": [], "excluded_reasons": {}, "closed": 0,
              "sources": sources if sources is not None else len(polls),
              "unwatched": [], "polls": polls}
    if silent is not None:
        report["silent"] = silent
    return report


def _poll(source_id, employer, outcome="error", error="HTTP 429", platform="workday"):
    return {"source_id": source_id, "employer": employer, "platform": platform,
            "outcome": outcome, "count": 0, "note": None, "error": error}


def _silent(source_id, employer, runs=24, last_ok=63, platform="workday"):
    return {"source_id": source_id, "employer": employer, "platform": platform,
            "runs": runs, "last_ok_run": last_ok, "error": "HTTP 429", "note": None}


def _lines(body: str) -> list[str]:
    """Whole lines, stripped. Asserting on a whole line, never on a substring: "run 1"
    is inside "run 11", and a check of that shape once passed over a wrong value."""
    return [line.strip() for line in body.splitlines()]


def _counts(body: str) -> dict[str, int]:
    """The SOURCE HEALTH count line, as {"ok": 1, "failed": 2, ..., "configured": 5}."""
    lines = _lines(body)
    line = lines[lines.index("SOURCE HEALTH") + 2]
    counts = {}
    for part in line.split(", "):
        number, label = part.split(" ", 1)
        counts[label] = int(number)
    return counts


def _subject_counts(subject: str) -> dict[str, int]:
    """{"failing": k, "silent": m} as the subject says them, 0 when absent."""
    found = {"failing": 0, "silent": 0}
    for part in subject.split(": ", 1)[1].split(", "):
        words = part.split()
        if words[-1] in found:
            found[words[-1]] = int(words[0])
    return found


NOTE = ["(a count of runs, not a diagnosis: a silent source is still",
        "polled every run, which is how its return would be noticed)"]


def test_the_digest_prints_silence_apart_from_todays_failure():
    report = _report(
        [_poll(1, "Acme"), _poll(2, "Example"), _poll(3, "Other", "ok", None)],
        silent=[_silent(1, "Acme")])
    lines = _lines(render.render_text(report))
    assert "FAILED  Example (workday)" in lines
    assert not [line for line in lines if line.startswith("FAILED  Acme")]
    assert "SILENT  Acme (workday)" in lines
    assert "no ok or short poll for 24 runs in a row, last in run 63" in lines
    assert "last reason: HTTP 429" in lines
    # Every configured source still accounted for, once.
    assert "1 ok, 0 returned nothing, 1 failed, 1 silent, 3 configured" in lines


def test_the_note_that_keeps_a_count_from_reading_as_a_diagnosis():
    """The one sentence that says what SILENT is not. Without it the section is a
    number beside a name, and a number beside a name reads as a verdict."""
    lines = _lines(render.render_text(
        _report([_poll(1, "Acme")], silent=[_silent(1, "Acme")])))
    start = lines.index(NOTE[0])
    assert lines[start:start + 2] == NOTE
    # Once for the section, not once per source.
    two = _lines(render.render_text(_report(
        [_poll(1, "Acme"), _poll(2, "Example")],
        silent=[_silent(1, "Acme"), _silent(2, "Example")])))
    assert two.count(NOTE[0]) == 1


def test_no_note_without_a_silent_source():
    lines = _lines(render.render_text(_report([_poll(1, "Acme")], silent=[])))
    assert NOTE[0] not in lines


@pytest.mark.parametrize("today", ["empty", "partial"])
def test_silent_by_the_rule_but_answering_today_is_printed_once(today):
    """The rule is "no `ok` in the last N", so a source can be in `report["silent"]`
    and still have answered today, empty or short. Not on production as measured, but
    allowed. It is printed under today's outcome, once; the counts still add up to
    the configured sources; and the subject says what the body says."""
    report = _report(
        [_poll(1, "Acme", today, None), _poll(2, "Example"),
         _poll(3, "Other", "ok", None)],
        silent=[_silent(1, "Acme")])
    body = render.render_text(report)
    lines = _lines(body)
    assert len([line for line in lines if "Acme (workday)" in line]) == 1
    assert "SILENT  Acme (workday)" not in lines
    counts = _counts(body)
    configured = counts.pop("configured")
    assert sum(counts.values()) == configured == report["sources"]
    said = _subject_counts(render.subject(report))
    assert said == {"failing": counts.get("failed", 0),
                    "silent": counts.get("silent", 0)}


def test_the_digest_names_no_cause():
    """The rule counts runs. It cannot tell a refusal from a board that moved."""
    body = render.render_text(_report([_poll(1, "Acme")], silent=[_silent(1, "Acme")]))
    assert "block" not in body.lower()


def test_a_source_that_never_answered_says_so():
    lines = _lines(render.render_text(_report(
        [_poll(1, "Acme")], silent=[_silent(1, "Acme", runs=12, last_ok=None)])))
    assert "no ok or short poll for 12 runs in a row, none on record" in lines


def test_a_sibling_on_the_same_platform_is_not_carried_along():
    """Two sources, one employer, one platform: only the silent one moves. Matched on
    name and platform, the one failing for the first time would leave FAILED too."""
    report = _report([_poll(1, "Acme"), _poll(2, "Acme")],
                     silent=[_silent(1, "Acme")])
    lines = _lines(render.render_text(report))
    assert lines.count("FAILED  Acme (workday)") == 1
    assert lines.count("SILENT  Acme (workday)") == 1


def test_a_report_without_the_silent_list_keeps_every_failure_loud():
    """A rebuilt digest carries neither ids nor `silent`: everything stays FAILED."""
    polls = [_poll(None, "Acme"), _poll(None, "Example")]
    for poll in polls:
        del poll["source_id"]
    body = render.render_text(_report(polls))
    assert "FAILED  Acme (workday)" in _lines(body)
    assert "FAILED  Example (workday)" in _lines(body)
    assert "SILENT" not in body


# --- the dashboard -------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch, offline_config):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    import importlib

    from vedetta import config as config_mod
    from vedetta.web import app as app_module
    importlib.reload(app_module)

    cfg = config_mod.load(tmp_path, offline_config)
    connection = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(connection, cfg.watchlist)
    connection.execute("UPDATE source SET verified_on='2026-10-08'")
    source_id = connection.execute("SELECT id FROM source").fetchone()[0]
    runs = _history(connection, ["ok"] + ["error"] * N, source_id=source_id)
    # A second route one run short of the threshold, which must NOT be listed.
    connection.execute(
        "INSERT INTO employer (key, display_name) VALUES ('near-corp', 'Near Corp')")
    near = connection.execute(
        "INSERT INTO source (employer_id, platform, identifier, verified_on) "
        "SELECT id, 'greenhouse', 'nearcorp', '2026-10-08' FROM employer "
        "WHERE key='near-corp'").lastrowid
    for run_id, outcome in zip(runs, ["ok", "ok"] + ["error"] * (N - 1)):
        connection.execute(
            "INSERT INTO source_poll (run_id, source_id, outcome, error) "
            "VALUES (?,?,?,?)", (run_id, near, outcome,
                                 "HTTP 503" if outcome == "error" else None))
    connection.commit()
    _precondition(
        [(s["employer"], s["runs"]) for s in
         run_mod.silent_sources(connection, threshold=N - 1)
         if s["employer"] == "Near Corp"] == [("Near Corp", N - 1)],
        "the second route is N-1 runs without an ok")
    # A third, that has never answered: its row says so instead of naming a run.
    connection.execute(
        "INSERT INTO employer (key, display_name) VALUES ('never-corp', 'Never Corp')")
    never = connection.execute(
        "INSERT INTO source (employer_id, platform, identifier, verified_on) "
        "SELECT id, 'greenhouse', 'nevercorp', '2026-10-08' FROM employer "
        "WHERE key='never-corp'").lastrowid
    for run_id in runs:
        connection.execute(
            "INSERT INTO source_poll (run_id, source_id, outcome, error) "
            "VALUES (?,?,'error','HTTP 503')", (run_id, never))
    connection.commit()
    connection.close()

    application = app_module.create_app()
    application.config.update(TESTING=True)
    return application.test_client(), runs


def test_the_dashboard_lists_it_in_the_same_words(client):
    test_client, runs = client
    body = test_client.get("/").data.decode("utf-8", "ignore")
    section = body.split("<h2>Silent</h2>", 1)
    _precondition(len(section) == 2, "the dashboard has a Silent section")
    section = section[1].split("</table>", 1)[0]
    # Whole cells, never substrings: "run 1" is inside "HTTP 429 in run 11" on the
    # same row, and an assertion of that shape let a wrong "Last ok" through.
    assert "<td>Example Corp</td>" in section
    assert f'<td class="small">run {runs[0]}</td>' in section
    assert f'<td class="small muted">HTTP 429 in run {runs[-1]}</td>' in section
    assert f'<td class="mono">{N}</td>' in section
    assert f"No ok or short poll for {N} runs in a row or more" in section
    assert "<th>Last ok or short</th>" in section
    never = section.split("<td>Never Corp</td>", 1)
    _precondition(len(never) == 2, "the source that never answered is listed")
    assert never[1].split("</tr>", 1)[0].count(
        '<td class="small">none on record</td>') == 1
    assert "not a diagnosis" in section
    assert "block" not in section.lower()
    assert "Near Corp" not in section, "one run short of the threshold is not silent"


# --------------------------------------------------------------------- the subject
# The subject is the half that gets read, and it counted every error as a failure.
# Three sources silent for 24 runs meant 24 consecutive subjects calling them
# failing - and once the body split them, the two halves of one mail disagreed,
# which is the defect already recorded in render.py over a different count.


def test_the_subject_splits_silence_from_todays_failure():
    report = _report(
        [_poll(1, "Acme"), _poll(2, "Example"), _poll(3, "Other"),
         _poll(4, "Fine", "ok", None)],
        silent=[_silent(1, "Acme"), _silent(3, "Other")])
    assert render.subject(report) == (
        "Vedetta: nothing new, 1 source failing, 2 sources silent")


def test_the_subject_says_nothing_of_silence_when_there_is_none():
    """No new bit appears on an ordinary day: the line does not get longer for free."""
    report = _report([_poll(1, "Acme"), _poll(2, "Fine", "ok", None)], silent=[])
    assert render.subject(report) == "Vedetta: nothing new, 1 source failing"


def test_the_subject_and_the_body_agree_on_the_counts():
    """The two halves of one mail. Disagreeing is the bug, not the wording."""
    report = _report(
        [_poll(1, "Acme"), _poll(2, "Example"), _poll(3, "Other", "ok", None)],
        silent=[_silent(1, "Acme")])
    assert render.subject(report) == (
        "Vedetta: nothing new, 1 source failing, 1 source silent")
    assert "1 ok, 0 returned nothing, 1 failed, 1 silent, 3 configured" in _lines(
        render.render_text(report))


def test_a_rebuilt_subject_keeps_every_failure_loud():
    """A rebuilt report carries no ids and no `silent`, so nothing is subtracted.

    The same side to be wrong on as the body: a failure named too loudly is read, and
    a silence called a failure is at worst the behaviour of every run before this one.
    """
    report = _report([_poll(1, "Acme"), _poll(2, "Example")])
    report["polls"] = [{k: v for k, v in p.items() if k != "source_id"}
                       for p in report["polls"]]
    assert render.subject(report) == "Vedetta: nothing new, 2 sources failing"


# --- a short answer is an answer (D27) -----------------------------------------------
#
# A board read over many days, budget by budget, is `partial` on each of them; the
# largest detail-reading board measured holds 1,409 postings and has held 2,730, so
# nine or more short days in a row are reachable. None of them is silence.


def test_nine_short_days_then_an_error_is_failed_not_silent(conn, tmp_path,
                                                            monkeypatch):
    """Counting only `ok` as an answer, this error would be the tenth run without one
    and print SILENT, for a source that answered every day before it."""
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    _history(conn, ["partial"] * (N - 1))
    report = run_mod.execute_in(conn, _config(tmp_path),
                                run_mod.start_run(conn, "manual", False))
    assert report["silent"] == []
    lines = _lines(render.render_text(report))
    assert "FAILED  Acme (mute)" in lines
    assert not [line for line in lines if line.startswith("SILENT")]


def test_ten_errors_in_a_row_after_a_short_day_are_still_silent(conn, tmp_path,
                                                                 monkeypatch):
    """The other side: what breaks the count is an answer, not any outcome. Ten
    errors after a short day are ten runs without one."""
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    runs = _history(conn, ["partial"] + ["error"] * (N - 1))
    report = run_mod.execute_in(conn, _config(tmp_path),
                                run_mod.start_run(conn, "manual", False))
    assert [(s["runs"], s["last_ok_run"]) for s in report["silent"]] == [(N, runs[0])]
    lines = _lines(render.render_text(report))
    assert "SILENT  Acme (mute)" in lines
    assert f"no ok or short poll for {N} runs in a row, last in run {runs[0]}" in lines


def test_a_short_day_among_errors_restarts_the_count(conn, tmp_path, monkeypatch):
    """Silent for N runs, then one short answer, then errors again: counted from the
    short day, so N - 1 runs, and today's error is FAILED."""
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    _history(conn, ["error"] * N + ["partial"] + ["error"] * (N - 2))
    report = run_mod.execute_in(conn, _config(tmp_path),
                                run_mod.start_run(conn, "manual", False))
    assert report["silent"] == []
    assert "FAILED  Acme (mute)" in _lines(render.render_text(report))


# --- what is at stake behind a silent source -----------------------------------------
#
# `run.silent_stakes` adds to each SILENT row how many of the employer's open postings
# no run has seen for SILENT_AFTER runs or more, how many of those are workable, and
# whether the employer has another enabled, verified source. The digest says it under
# the entry, with what switching the source off does in that case; the dashboard
# shows the counts in a column. Every count here is checked against a number written
# into the test, not only against another query: a join that counts a posting once
# per sighting or per label, a closed posting or another employer's posting would
# otherwise agree with itself.

from vedetta import facets  # noqa: E402
from vedetta import noroute  # noqa: E402
from vedetta.digest import dispatch, outbox  # noqa: E402

SILENT_KEYS = {"source_id", "employer", "platform", "runs", "last_ok_run", "error",
               "note"}
STAKES_KEYS = SILENT_KEYS | {"employer_key", "open_unseen", "workable_unseen",
                             "other_source"}
LEVER = "to stop watching it, set enabled: false on this source in the watchlist file;"
SIBLING = ["the employer keeps another source and is not listed under TO BE ENDED, but",
           "postings its remaining sources do not list can then be closed"]
UNTIL = "until then its postings stay open and counted. With it off the employer has no"


def _alone() -> list[str]:
    """The lines for an employer with no other route, the no-route rule at work; the
    day count read now."""
    return [UNTIL,
            "route to poll: they are listed under TO BE ENDED and ended after"
            f" {noroute.WAIT_DAYS} run days"]


def _alone_rule_off() -> list[str]:
    """The lines for an employer with no other route, the no-route rule switched off."""
    return [UNTIL,
            "route to poll and, with the no-route rule switched off, they stay open"]


def _rule(state: str) -> dict:
    """A report's no-route block in the given state, with every key the digest reads."""
    return {"state": state, "ended": [], "restored": [], "pending": [],
            "held_total": 0, "without_route": None, "limit": 50,
            "wait_days": noroute.WAIT_DAYS, "failed_step": "end", "error": "invented"}


def _count_line(n: int, workable: int) -> str:
    noun = "posting" if n == 1 else "postings"
    return (f"{n} open {noun} of this employer unseen for {run_mod.SILENT_AFTER} runs"
            f" or more, {workable} workable")


def _posting(conn, employer_id, title, last_seen, workable=1, closed=None,
             sightings=1, labels=0, source_id=1) -> int:
    posting_id = conn.execute(
        "INSERT INTO posting (employer_id, title, title_norm, first_seen_run, "
        "last_seen_run, closed_run, workable) VALUES (?,?,?,?,?,?,?)",
        (employer_id, title, title.lower(), 1, last_seen, closed, workable)).lastrowid
    for n in range(sightings):
        conn.execute(
            "INSERT INTO sighting (run_id, source_id, posting_id, platform_key, "
            "content_hash) VALUES (?,?,?,?,?)",
            (last_seen - n, source_id, posting_id, f"k-{posting_id}", "h"))
    for n in range(labels):
        conn.execute(
            "INSERT INTO label (posting_id, rule_id, kind, severity, explain, "
            "produced_by, created_at) VALUES (?,?,?,?,?,?,?)",
            (posting_id, f"rule-{n}", "fit", "info", "invented", "rules",
             "2026-12-01T00:00:00Z"))
    return posting_id


@pytest.fixture()
def staked(conn):
    """Acme's source 1 silent for N + 2 runs; Acme's postings at every edge.

    Open and unseen: one exactly N runs behind (workable, three sightings, two labels)
    and one N + 3 behind (not workable). Not counted: one N - 1 behind, one closed,
    and one of another employer, unseen and workable. So the counts are 2 and 1.
    """
    runs = _history(conn, ["ok"] * 4 + ["error"] * (N + 2))
    latest = runs[-1]
    conn.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (2, 'globex', 'Globex')")
    conn.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (3, 2, 'mute', 'globex', '2026-10-08')")
    _posting(conn, 1, "Role at the edge", latest - N, workable=1, sightings=3, labels=2)
    _posting(conn, 1, "Role long unseen", latest - N - 3, workable=0)
    _posting(conn, 1, "Role one short", latest - N + 1, workable=1)
    _posting(conn, 1, "Role closed", latest - N - 2, workable=1, closed=latest - 1)
    _posting(conn, 2, "Role elsewhere", latest - N - 1, workable=1, source_id=3)
    conn.commit()
    _precondition(conn.execute("SELECT max(id) FROM run").fetchone()[0] == latest,
                  "the history's last run is the latest run")
    _precondition(conn.execute(
        "SELECT count(*) FROM sighting s JOIN posting p ON p.id = s.posting_id "
        "WHERE p.title = 'Role at the edge'").fetchone()[0] == 3,
        "the posting at the edge has three sightings")
    return latest


def test_the_counts_for_a_silent_source_with_stale_postings(conn, staked):
    """Exactly N runs behind is unseen and N - 1 is not; a closed posting and another
    employer's are not counted; a posting with several sightings and labels counts
    once."""
    (row,) = run_mod.silent_stakes(conn, run_mod.silent_sources(conn))
    assert (row["employer_key"], row["open_unseen"], row["workable_unseen"],
            row["other_source"]) == ("acme", 2, 1, False)


def test_the_counts_agree_with_the_postings_filter(conn, staked):
    """The same rule as the list the dashboard links to, at scope all and workable."""
    (row,) = run_mod.silent_stakes(conn, run_mod.silent_sources(conn))
    every = facets.total(conn, facets.Selection(scope="all", unseen=True,
                                                employer=["acme"]))
    workable = facets.total(conn, facets.Selection(scope="workable", unseen=True,
                                                   employer=["acme"]))
    assert (row["open_unseen"], row["workable_unseen"]) == (every, workable) == (2, 1)


def test_the_rows_given_are_not_changed(conn, staked):
    """A failure half way must leave the run holding the rows of silent_sources."""
    rows = run_mod.silent_sources(conn)
    before = copy.deepcopy(rows)
    out = run_mod.silent_stakes(conn, rows)
    assert rows == before
    assert [set(row) for row in out] == [STAKES_KEYS]


@pytest.mark.parametrize("threshold", [0, N])
def test_silent_sources_keeps_its_seven_keys(conn, staked, threshold):
    """The API calls silent_sources with threshold 0 and reads named keys only, so its
    golden file would not see a key added here."""
    rows = run_mod.silent_sources(conn, threshold=threshold)
    _precondition(bool(rows), "at least one row to look at")
    assert [set(row) for row in rows] == [SILENT_KEYS] * len(rows)


@pytest.mark.parametrize("other, expected", [
    ("enabled and verified", True),
    ("switched off", False),
    ("not verified", False),
    ("of another employer", False),
    ("none", False),
])
def test_another_route_counts_only_when_enabled_verified_and_the_employers(
        conn, staked, other, expected):
    """Only another enabled, verified source of the same employer keeps the employer
    out of the no-route rule; the silent source itself is not "another"."""
    if other == "of another employer":
        conn.execute("UPDATE source SET enabled=1 WHERE id=3")   # Globex's, enabled
    elif other != "none":
        enabled, verified = {"enabled and verified": (1, "2026-10-08"),
                             "switched off": (0, "2026-10-08"),
                             "not verified": (1, None)}[other]
        conn.execute(
            "INSERT INTO source (id, employer_id, platform, identifier, enabled, "
            "verified_on) VALUES (2, 1, 'clean', 'acme', ?, ?)", (enabled, verified))
    conn.commit()
    rows = [r for r in run_mod.silent_sources(conn) if r["source_id"] == 1]
    _precondition(len(rows) == 1, "Acme's source 1 is silent")
    (row,) = run_mod.silent_stakes(conn, rows)
    assert row["other_source"] is expected
    assert (row["open_unseen"], row["workable_unseen"]) == (2, 1)


def test_two_silent_sources_of_one_employer_each_carry_its_counts(conn, staked):
    """The counts are the employer's: `posting` has no source. Each silent source of
    Acme shows Acme's two, and each is the other's other route."""
    conn.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (2, 1, 'clean', 'acme', '2026-10-08')")
    for run_id in range(1, staked + 1):
        conn.execute("INSERT INTO source_poll (run_id, source_id, outcome, error) "
                     "VALUES (?, 2, 'error', 'HTTP 503')", (run_id,))
    conn.commit()
    rows = run_mod.silent_stakes(conn, run_mod.silent_sources(conn))
    acme = sorted((r["source_id"], r["open_unseen"], r["workable_unseen"],
                   r["other_source"]) for r in rows if r["employer_key"] == "acme")
    assert acme == [(1, 2, 1, True), (2, 2, 1, True)]
    body = render.render_text(_report(
        [_poll(1, "Acme"), _poll(2, "Acme", platform="other")],
        silent=[r for r in rows if r["employer_key"] == "acme"]))
    assert _lines(body).count(_count_line(2, 1)) == 2
    # Both are silent, so neither watches the other's postings; each entry still prints
    # the lines for an employer with another source, and so each says the same.
    pad = " " * 10
    for name, platform in [("Acme", "workday"), ("Acme", "other")]:
        assert _entry(body, name, platform)[-4:] == [
            pad + _count_line(2, 1), pad + LEVER] + [pad + line for line in SIBLING]


def test_a_second_route_that_resighted_the_postings_gives_zero_and_no_line(conn):
    """Source 1 silent, source 2 answering and listing the same postings in the
    latest run: nothing is unseen, so no count line; the lever says the other route
    keeps watch."""
    runs = _history(conn, ["ok"] + ["error"] * N)
    conn.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (2, 1, 'clean', 'acme', '2026-10-08')")
    for run_id in runs:
        conn.execute("INSERT INTO source_poll (run_id, source_id, outcome) "
                     "VALUES (?, 2, 'ok')", (run_id,))
    for title in ("Role one", "Role two"):
        _posting(conn, 1, title, runs[-1], source_id=2, sightings=2)
    conn.commit()
    (row,) = run_mod.silent_stakes(conn, run_mod.silent_sources(conn))
    assert (row["open_unseen"], row["workable_unseen"], row["other_source"]) == (
        0, 0, True)
    lines = _lines(render.render_text(_report([_poll(1, "Acme"),
                                               _poll(2, "Acme", "ok", None)],
                                              silent=[row])))
    assert not [line for line in lines if "unseen for" in line]
    assert [LEVER] + SIBLING == lines[lines.index(LEVER):lines.index(LEVER) + 3]


# --- the digest's lines ----------------------------------------------------------------

def _staked_row(source_id, employer, unseen, workable, other, key="acme"):
    return {**_silent(source_id, employer), "employer_key": key,
            "open_unseen": unseen, "workable_unseen": workable, "other_source": other}


def _entry(body: str, name: str, platform: str = "workday") -> list[str]:
    """The raw lines of one SILENT entry, from its own line to the next entry or
    the section's note."""
    raw = body.splitlines()
    start = raw.index(f"  SILENT  {name} ({platform})")
    end = start + 1
    while end < len(raw) and raw[end].startswith(" " * 10):
        end += 1
    return raw[start:end]


def test_the_count_line_and_the_lever_for_an_employer_with_no_other_route():
    body = render.render_text(_report([_poll(1, "Acme")],
                                      silent=[_staked_row(1, "Acme", 5, 2, False)]))
    pad = " " * 10
    assert _entry(body, "Acme") == [
        "  SILENT  Acme (workday)",
        f"{pad}no ok or short poll for 24 runs in a row, last in run 63",
        f"{pad}last reason: HTTP 429",
        pad + _count_line(5, 2),
        pad + LEVER,
    ] + [pad + line for line in _alone()]
    # The section's note follows, word for word as before, once.
    lines = _lines(body)
    assert lines[lines.index(NOTE[0]):lines.index(NOTE[0]) + 2] == NOTE
    assert lines.count(NOTE[0]) == 1


def test_the_exact_words_singular_and_plural():
    one = _lines(render.render_text(_report(
        [_poll(1, "Acme")], silent=[_staked_row(1, "Acme", 1, 0, False)])))
    assert (f"1 open posting of this employer unseen for {N} runs or more, 0 workable"
            in one)
    two = _lines(render.render_text(_report(
        [_poll(1, "Acme")], silent=[_staked_row(1, "Acme", 2, 2, False)])))
    assert (f"2 open postings of this employer unseen for {N} runs or more, 2 workable"
            in two)


def test_the_threshold_in_the_line_is_read_from_the_run_module(monkeypatch):
    monkeypatch.setattr(run_mod, "SILENT_AFTER", 7)
    lines = _lines(render.render_text(_report(
        [_poll(1, "Acme")], silent=[_staked_row(1, "Acme", 3, 1, False)])))
    assert "3 open postings of this employer unseen for 7 runs or more, 1 workable" in lines


def test_the_day_count_in_the_lever_is_read_from_the_rule(monkeypatch):
    monkeypatch.setattr(noroute, "WAIT_DAYS", 5)
    lines = _lines(render.render_text(_report(
        [_poll(1, "Acme")], silent=[_staked_row(1, "Acme", 3, 1, False)])))
    assert ("route to poll: they are listed under TO BE ENDED and ended after 5 run days"
            in lines)


def test_no_count_line_at_zero_and_the_lever_stays():
    body = render.render_text(_report([_poll(1, "Acme")],
                                      silent=[_staked_row(1, "Acme", 0, 0, False)]))
    entry = [line.strip() for line in _entry(body, "Acme")]
    assert not [line for line in entry if "unseen for" in line]
    assert entry[-3:] == [LEVER] + _alone()


def test_the_lever_follows_the_case_of_each_entry():
    """Two silent sources, one in each case: each entry carries its own variant, which
    one note for the section could not."""
    body = render.render_text(_report(
        [_poll(1, "Acme"), _poll(2, "Example")],
        silent=[_staked_row(1, "Acme", 4, 1, True),
                _staked_row(2, "Example", 3, 3, False, key="example")]))
    acme = [line.strip() for line in _entry(body, "Acme")]
    example = [line.strip() for line in _entry(body, "Example")]
    assert acme[-4:] == [_count_line(4, 1), LEVER] + SIBLING
    assert example[-4:] == [_count_line(3, 3), LEVER] + _alone()
    joined = " ".join(acme)
    assert "until then" not in joined and "ended after" not in joined


def _entry_after_the_lever(body: str, name: str, platform: str = "workday") -> list[str]:
    """The lines of one entry from its lever on, stripped."""
    entry = [line.strip() for line in _entry(body, name, platform)]
    return entry[entry.index(LEVER):]


@pytest.mark.parametrize("state", [None, "failed", "held", "deferred", "not_scheduled"])
def test_no_other_source_and_the_rule_at_work_lists_the_employer_under_to_be_ended(
        state, monkeypatch):
    """Anything but "off" (absent included) means the rule is in force: switching the
    source off lists the employer, and the day count is the rule's, read now."""
    monkeypatch.setattr(noroute, "WAIT_DAYS", 9)
    report = _report([_poll(1, "Acme")], silent=[_staked_row(1, "Acme", 4, 1, False)])
    if state is not None:
        report["no_route"] = _rule(state)
    body = render.render_text(report)
    assert _entry_after_the_lever(body, "Acme") == [
        LEVER, UNTIL,
        "route to poll: they are listed under TO BE ENDED and ended after 9 run days"]


def test_no_other_source_and_the_rule_off_says_the_postings_stay_open():
    report = _report([_poll(1, "Acme")], silent=[_staked_row(1, "Acme", 4, 1, False)])
    report["no_route"] = _rule("off")
    body = render.render_text(report)
    tail = _entry_after_the_lever(body, "Acme")
    assert tail == [LEVER] + _alone_rule_off()
    entry = " ".join(_entry(body, "Acme"))
    assert "TO BE ENDED" not in entry and "ended after" not in entry


def test_another_source_says_the_employer_keeps_it_and_promises_no_ending():
    """Whatever the rule's state: with another route the no-route rule does not list
    the employer, and the remaining sources' polls can close what they do not list."""
    for state in (None, "off", "failed"):
        report = _report([_poll(1, "Acme")],
                         silent=[_staked_row(1, "Acme", 4, 1, True)])
        if state is not None:
            report["no_route"] = _rule(state)
        body = render.render_text(report)
        assert _entry_after_the_lever(body, "Acme") == [LEVER] + SIBLING
        entry = " ".join(_entry(body, "Acme"))
        assert "until then" not in entry and "ended after" not in entry


def test_an_other_source_enabled_but_not_verified_is_no_route(conn, staked):
    """Switching the silent source off would leave no enabled, verified source, so the
    entry prints the no-route lines: built by silent_stakes, not by hand."""
    conn.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, enabled, "
        "verified_on) VALUES (2, 1, 'clean', 'acme', 1, NULL)")
    conn.commit()
    rows = [r for r in run_mod.silent_sources(conn) if r["source_id"] == 1]
    (row,) = run_mod.silent_stakes(conn, rows)
    assert row["other_source"] is False
    body = render.render_text(_report([_poll(1, "Acme")], silent=[row]))
    assert _entry_after_the_lever(body, "Acme") == [LEVER] + _alone()


def test_an_entry_without_the_counts_prints_as_before():
    """The run's guard drops the counts: the entry is the one of a plain row."""
    plain = render.render_text(_report([_poll(1, "Acme")], silent=[_silent(1, "Acme")]))
    assert _entry(plain, "Acme") == [
        "  SILENT  Acme (workday)",
        " " * 10 + "no ok or short poll for 24 runs in a row, last in run 63",
        " " * 10 + "last reason: HTTP 429"]


def test_the_counts_and_the_lever_come_after_the_polls_note():
    """A failing poll keeps the adapter's note, which prints under the reason: the
    count line and the lever follow the entry's existing lines, the note among them."""
    poll = {**_poll(1, "Acme"), "note": "invented note from the adapter"}
    body = render.render_text(_report([poll],
                                      silent=[_staked_row(1, "Acme", 5, 2, False)]))
    pad = " " * 10
    assert _entry(body, "Acme") == [
        "  SILENT  Acme (workday)",
        f"{pad}no ok or short poll for 24 runs in a row, last in run 63",
        f"{pad}last reason: HTTP 429",
        f"{pad}invented note from the adapter",
        pad + _count_line(5, 2),
        pad + LEVER,
    ] + [pad + line for line in _alone()]


# --- through real runs -----------------------------------------------------------------

class _Flaky(_Refusing):
    """Answers with two postings while `answering` is set, refuses after."""
    answering = True

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        if not type(self).answering:
            raise AdapterError("HTTP 429 with no Retry-After", http_status=429)
        return [RawPosting(platform_key="m-1", title="Site Reliability Engineer",
                           location="Dublin, Ireland"),
                RawPosting(platform_key="m-2", title="Platform Engineer",
                           location="Dublin, Ireland")]


def test_replay_ten_failing_runs_close_nothing_and_print_the_line(conn, tmp_path,
                                                                  monkeypatch):
    """One run that records two postings, then N refusals through run.execute. The
    postings stay open, the source stays enabled, and the N-th run's SILENT entry
    says two are unseen, one workable, with the no-other-route lever."""
    flaky = type("Flaky", (_Flaky,), {"answering": True})
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", flaky)
    config = _config(tmp_path)
    run_mod.execute(conn, config, trigger="manual")
    _precondition(conn.execute(
        "SELECT count(*) FROM posting WHERE employer_id=1 AND closed_run IS NULL"
    ).fetchone()[0] == 2, "two open postings recorded")
    conn.execute("UPDATE posting SET workable=0 WHERE title='Platform Engineer'")
    conn.commit()
    flaky.answering = False
    reports = [run_mod.execute(conn, config, trigger="manual") for _ in range(N)]
    _precondition(all(r["silent"] == [] for r in reports[:-1]),
                  "silent only from the N-th refusal")
    (row,) = reports[-1]["silent"]
    assert (row["open_unseen"], row["workable_unseen"], row["other_source"]) == (
        2, 1, False)
    assert conn.execute(
        "SELECT count(*) FROM posting WHERE employer_id=1 AND closed_run IS NULL"
    ).fetchone()[0] == 2
    assert conn.execute("SELECT enabled FROM source WHERE id=1").fetchone()[0] == 1
    entry = [line.strip() for line in _entry(render.render_text(reports[-1]), "Acme",
                                             "mute")]
    assert entry[-4:] == [_count_line(2, 1), LEVER] + _alone()


def test_another_source_listing_other_postings_closes_what_it_does_not_list(
        conn, tmp_path, monkeypatch):
    """The sentence under the entry is true to the run. Source 1 is silent and source 2,
    of the same employer, answers and lists a posting source 1 never listed. The entry
    says the employer keeps another source and promises no ending. Then source 1 is
    switched off, as the watchlist's sync leaves it, and the next run's complete poll of
    source 2 closes the postings it does not list, keeps the one it lists, and the
    employer is never under the no-route rule."""
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    monkeypatch.setitem(run_mod.ADAPTERS, "clean", _Answering)
    conn.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (2, 1, 'clean', 'acme', '2026-10-08')")
    history = _history(conn, ["ok"] + ["error"] * (N - 1))
    for run_id in history:
        conn.execute("INSERT INTO source_poll (run_id, source_id, outcome) "
                     "VALUES (?, 2, 'ok')", (run_id,))
    stale = [_posting(conn, 1, "Role stale one", history[0], workable=1),
             _posting(conn, 1, "Role stale two", history[0], workable=0)]
    conn.commit()
    config = _config(tmp_path)

    report = run_mod.execute_in(conn, config, run_mod.start_run(conn, "manual", False))
    (row,) = report["silent"]
    assert (row["source_id"], row["open_unseen"], row["workable_unseen"],
            row["other_source"]) == (1, 2, 1, True)
    body = render.render_text(report)
    assert _entry_after_the_lever(body, "Acme", "mute") == [LEVER] + SIBLING
    listed = conn.execute(
        "SELECT id FROM posting WHERE employer_id=1 AND title='Site Reliability Engineer'"
    ).fetchone()
    _precondition(listed is not None, "source 2's own posting is recorded")
    _precondition(conn.execute(
        "SELECT count(*) FROM posting WHERE closed_run IS NULL").fetchone()[0] == 3,
        "nothing closed while the silent source still fails")

    conn.execute("UPDATE source SET enabled=0 WHERE id=1")
    conn.commit()
    report = run_mod.execute_in(conn, config, run_mod.start_run(conn, "manual", False))

    closed = {r[0]: r[1] for r in conn.execute(
        "SELECT id, closed_run FROM posting WHERE employer_id=1")}
    assert all(closed[pid] is not None for pid in stale)
    assert closed[listed[0]] is None
    assert report["closed"] == 2
    assert 1 not in [r["employer_id"] for r in noroute.off_route(conn)]
    _precondition(isinstance(report.get("no_route"), dict), "the report has a no-route block")
    assert 1 not in [r["employer_id"] for r in report["no_route"]["pending"]]


class _Notes:
    """A reporter that keeps its notes and ignores everything else it is told."""

    def __init__(self):
        self.notes: list[str] = []

    def note(self, text):
        self.notes.append(text)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


@pytest.mark.parametrize("broken", [False, True, "sqlite"])
def test_a_failing_stakes_query_costs_the_counts_and_nothing_else(
        tmp_path, offline_config, monkeypatch, broken):
    """After the polls are committed: the run completes, the digest is queued, and
    the SILENT entry prints as before; the reporter says why. Unbroken, the same run
    prints the count line, so its absence is the guard's doing."""
    from vedetta import config as config_mod
    cfg = config_mod.load(tmp_path, offline_config)
    connection = db_mod.connect(cfg.db_path)
    connection.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (1, 'acme', 'Acme')")
    connection.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (1, 1, 'mute', 'acme', '2026-10-08')")
    connection.commit()
    runs = _history(connection, ["ok"] + ["error"] * (N - 1))
    _posting(connection, 1, "Role kept open", runs[0])
    connection.commit()
    monkeypatch.setitem(run_mod.ADAPTERS, "mute", _Refusing)
    if broken:
        # True: a RuntimeError. "sqlite": what a locked or corrupt file raises, which is
        # no RuntimeError: a guard narrowed to that type would let it stop the run.
        error = sqlite3.OperationalError if broken == "sqlite" else RuntimeError

        def boom(conn, rows):
            raise error("stakes query broken on purpose")
        monkeypatch.setattr(run_mod, "silent_stakes", boom)
    reporter = _Notes()
    live = run_mod.execute(connection, cfg, trigger="manual", reporter=reporter)
    outcome = dispatch.dispatch(connection, cfg, live)
    connection.close()

    assert outcome.action == "queued", outcome.detail
    queued = [p for p in outbox.pending(cfg.db_path) if p.run_id == live["run_id"]]
    assert len(queued) == 1
    lines = _lines(queued[0].body)
    assert "SILENT  Acme (mute)" in lines
    note = ("silent stakes not computed, SILENT entries carry no counts: "
            "stakes query broken on purpose")
    if broken:
        assert note in reporter.notes
        assert [set(row) for row in live["silent"]] == [SILENT_KEYS]
        assert not [line for line in lines if "unseen for" in line]
        assert LEVER not in lines
    else:
        assert note not in reporter.notes
        assert _count_line(1, 1) in lines
        assert LEVER in lines


# --- the dashboard's column ------------------------------------------------------------

@pytest.fixture()
def staked_client(tmp_path, monkeypatch, offline_config):
    """Two silent sources: Acme Corp with two unseen postings, one workable, and Quiet
    Ltd with none."""
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    import importlib

    from vedetta import config as config_mod
    from vedetta.web import app as app_module
    importlib.reload(app_module)

    cfg = config_mod.load(tmp_path, offline_config)
    connection = db_mod.connect(cfg.db_path)
    for row in [(1, "acme-corp", "Acme Corp"), (2, "quiet-ltd", "Quiet Ltd")]:
        connection.execute(
            "INSERT INTO employer (id, key, display_name) VALUES (?,?,?)", row)
        connection.execute(
            "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
            "VALUES (?, ?, 'mute', ?, '2026-10-08')", (row[0], row[0], row[1]))
    runs = _history(connection, ["error"] * (N + 1), source_id=1)
    for run_id in runs:
        connection.execute("INSERT INTO source_poll (run_id, source_id, outcome, error) "
                           "VALUES (?, 2, 'error', 'HTTP 503')", (run_id,))
    _posting(connection, 1, "Role one", runs[0], workable=1)
    _posting(connection, 1, "Role two", runs[0], workable=0)
    connection.commit()
    connection.close()
    application = app_module.create_app()
    application.config.update(TESTING=True)
    return application.test_client()


def _silent_section(client) -> tuple[int, str]:
    response = client.get("/")
    body = response.data.decode("utf-8", "ignore")
    parts = body.split("<h2>Silent</h2>", 1)
    _precondition(len(parts) == 2, "the dashboard has a Silent section")
    return response.status_code, parts[1].split("</table>", 1)[0]


def _row(section: str, name: str) -> str:
    parts = section.split(f"<td>{name}</td>", 1)
    _precondition(len(parts) == 2, f"{name} is listed")
    return parts[1].split("</tr>", 1)[0]


def test_the_dashboard_shows_the_counts_linked_to_the_list(staked_client):
    status, section = _silent_section(staked_client)
    assert status == 200
    assert "<th>Open postings unseen</th>" in section
    assert ('<td><a href="/postings?employer=acme-corp&amp;unseen=1&amp;scope=all">2</a>'
            " (1 workable)</td>") in _row(section, "Acme Corp")
    quiet = _row(section, "Quiet Ltd")
    assert quiet.count("<td>0</td>") == 1
    assert "<a " not in quiet and "workable" not in quiet
    assert "could not be computed" not in section
    assert "set enabled: false" not in section


def test_the_dashboard_link_finds_the_counted_postings(staked_client):
    """The link, followed, lists both unseen postings, the one not workable included."""
    import html
    _, section = _silent_section(staked_client)
    href = _row(section, "Acme Corp").split('<a href="', 1)[1].split('"', 1)[0]
    response = staked_client.get(html.unescape(href))
    assert response.status_code == 200
    body = response.data.decode("utf-8", "ignore")
    assert "Role one" in body and "Role two" in body


@pytest.mark.parametrize("error", [RuntimeError, sqlite3.OperationalError])
def test_a_failing_stakes_query_costs_the_column_not_the_dashboard(staked_client,
                                                                   monkeypatch, error):
    def boom(conn, rows):
        raise error("stakes query broken on purpose")

    monkeypatch.setattr(run_mod, "silent_stakes", boom)
    status, section = _silent_section(staked_client)
    assert status == 200
    assert '<p class="small">The unseen counts could not be computed.</p>' in section
    assert "<th>Open postings unseen</th>" not in section
    assert "workable)" not in section
    assert "<td>Acme Corp</td>" in section and "<td>Quiet Ltd</td>" in section


def test_unseen_postings_none_of_them_workable_still_show_the_linked_count(
        staked_client, tmp_path, offline_config):
    """The cell is chosen by the open count, not the workable one: an employer whose
    unseen open postings are all outside the list shows the linked count and
    "(0 workable)", not a bare 0."""
    from vedetta import config as config_mod
    cfg = config_mod.load(tmp_path, offline_config)
    connection = db_mod.connect(cfg.db_path)
    connection.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (3, 'dim-ltd', 'Dim Ltd')")
    connection.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (3, 3, 'mute', 'dim-ltd', '2026-10-08')")
    runs = [r[0] for r in connection.execute("SELECT id FROM run ORDER BY id")]
    for run_id in runs:
        connection.execute("INSERT INTO source_poll (run_id, source_id, outcome, error) "
                           "VALUES (?, 3, 'error', 'HTTP 503')", (run_id,))
    _posting(connection, 3, "Role one", runs[0], workable=0)
    _posting(connection, 3, "Role two", runs[0], workable=0)
    connection.commit()
    connection.close()
    status, section = _silent_section(staked_client)
    assert status == 200
    assert ('<td><a href="/postings?employer=dim-ltd&amp;unseen=1&amp;scope=all">2</a>'
            " (0 workable)</td>") in _row(section, "Dim Ltd")
    assert "<td>0</td>" not in _row(section, "Dim Ltd")
