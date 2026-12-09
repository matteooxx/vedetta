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
