"""`vedetta/api/reads.py`: the read verbs `runs`, `run`, `sources`, `source`,
`postings`, `posting`, then `outbox`, `outbox-show`, `digest-preview`, `config`,
`config-check`, `dedupe-report`, `backfill-report`, `check`
(docs/agent-interface.md, section 6). The second half's tests are in their own
section at the end, on the same fixture with a few rows and a configuration
directory added.

The fixture database is built here with the project's own `db.connect` and invented
names only, `.invalid` hosts (ADR-0013). It holds an `error` and a `partial` poll, a
source whose platform has no adapter in this build, an employer no source watches, a
posting whose `raw` is not empty, enough postings to page more than twice, and a run
left `running` with no sign of life for days.

The clock `progress`, `outbox` and the digest's renderer read is frozen, so nothing in a golden file depends on when the
suite runs. The golden files are compared as text, serialised with sorted keys: a
removed or renamed key, or a changed type (`true` against `1`), fails. To rewrite them
on purpose, run with `VEDETTA_API_GOLDEN_WRITE=1`: the run then fails on every golden
it wrote, so a rewrite can never pass silently, and the diff is reviewed by hand."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

import pytest

import form_token

from vedetta import db as db_mod
from vedetta import facets
from vedetta import progress
from vedetta.api import core, reads
from vedetta.digest import outbox
from vedetta.digest import render
from vedetta.digest import status as digest_status

# The open-watcher of the tests of `vedetta/api/core.py`, reused, not copied.
from test_api_core import _opens_on

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLDEN = os.path.join(ROOT, "tests", "api_golden")
CONTRACT = os.path.join(ROOT, "docs", "agent-interface.md")

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
RAW_MARKER = "RAW-PAYLOAD-MARKER-do-not-answer"
NO_ADAPTER = "example-ats"


class _Frozen(datetime):
    """`datetime` with `now` held at NOW: what `progress` reads the time with."""
    at = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz) if tz is not None else cls.at.replace(tzinfo=None)


@pytest.fixture()
def clock(monkeypatch):
    monkeypatch.setattr(_Frozen, "at", NOW)
    monkeypatch.setattr(progress, "datetime", _Frozen)
    # The outbox's ages and the digest's date line: the second half's goldens.
    monkeypatch.setattr(outbox, "datetime", _Frozen)
    monkeypatch.setattr(render, "datetime", _Frozen)
    return _Frozen


def _t(day: int, hour: int = 6, minute: int = 0) -> str:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).isoformat(
        timespec="seconds")


def _build(path):
    """The fixture database, made the way the application makes it, then filled."""
    conn = db_mod.connect(path)
    x = conn.execute
    for row in [
        (1, "example-corp", "Example Corp", "https://example-corp.invalid",
         "https://example-corp.invalid/careers", 1),
        (2, "fictional-labs", "Fictional Labs", "https://fictional-labs.invalid",
         "https://fictional-labs.invalid/jobs", 1),
        # Watched by no verified source: unwatched.
        (3, "nowhere-works", "Nowhere Works", "https://nowhere-works.invalid",
         "https://nowhere-works.invalid/jobs", 1),
        # Switched off: neither polled nor unwatched.
        (4, "dormant-co", "Dormant Co", None, "https://dormant-co.invalid/careers", 0),
    ]:
        x("INSERT INTO employer (id, key, display_name, homepage, careers_url, enabled) "
          "VALUES (?,?,?,?,?,?)", row)
    for row in [
        (1, 1, "greenhouse", "examplecorp", None, "2026-11-01", 1, "ok", None),
        # A platform this build has no adapter for.
        (2, 2, NO_ADAPTER, "fictional", None, "2026-11-02", 1, "failing",
         '{"board": "main"}'),
        (3, 2, "workday", "fictionallabs", "https://fictional-labs.invalid/wday",
         "2026-11-03", 1, "ok", '{"site": "External"}'),
        (4, 3, "ashby", "nowhere", None, None, 1, "unknown", None),     # unverified
        (5, 1, "smartrecruiters", "ExampleCorp", None, "2026-11-04", 0, "ok", None),
        (6, 4, "greenhouse", "dormant", None, "2026-11-05", 1, "ok", None),
    ]:
        x("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
          "verified_on, enabled, health, params) VALUES (?,?,?,?,?,?,?,?,?)", row)

    # Runs 1-11 finished (11 failed), 12 left running since 2026-12-12 06:05.
    for run_id in range(1, 12):
        state, error = ("failed", "the run stopped: example failure") if run_id == 11 \
            else ("finished", None)
        x("INSERT INTO run (id, started_at, finished_at, trigger, seeding, digest_sent, "
          "state, heartbeat_at, error) VALUES (?,?,?,?,?,?,?,?,?)",
          (run_id, _t(run_id), _t(run_id, 6, 10), "manual" if run_id == 3 else "cron",
           1 if run_id == 1 else 0, 1 if run_id == 2 else 0, state,
           _t(run_id, 6, 10), error))
    x("INSERT INTO run (id, started_at, trigger, seeding, state, heartbeat_at) "
      "VALUES (12, ?, 'cron', 0, 'running', ?)", (_t(12), _t(12, 6, 5)))

    def poll(run_id, source_id, outcome, status, items, ms, error=None, note=None):
        x("INSERT INTO source_poll (run_id, source_id, outcome, http_status, item_count, "
          "duration_ms, error, note) VALUES (?,?,?,?,?,?,?,?)",
          (run_id, source_id, outcome, status, items, ms, error, note))

    for run_id in range(1, 12):
        if run_id == 11:
            poll(run_id, 1, "error", 503, None, 900, "HTTP 503 from the board")
        else:
            poll(run_id, 1, "ok", 200, 3, 400 + run_id)
        poll(run_id, 2, "error", None, None, 0,
             f"this build has no adapter for '{NO_ADAPTER}' - the source is fine, the "
             f"running image is out of date")
        if run_id == 4:
            poll(run_id, 3, "partial", 200, 4, 2500,
                 note="the listing changed while it was paged")
        else:
            poll(run_id, 3, "ok", 200, 4, 1200 + run_id)
    poll(12, 1, "ok", 200, 3, 450)

    for row in [
        # id, employer, title, location, first, last, closed, workable, blocked_by,
        # remote, hybrid, published_at, raw
        (1, 1, "Platform Engineer", "Dublin, Ireland", 1, 12, None, 1, None, 0, 0,
         "2026-11-28", '{"id": "p1"}'),
        (2, 1, "Data Analyst", "Remote", 1, 12, None, 1, None, 1, 0, "2026-11-29",
         '{"id": "p2"}'),
        (3, 2, "Backend Developer", "Galway, Ireland", 4, 11, None, 1, None, 0, 0,
         "2026-12-03", json.dumps({"content": RAW_MARKER + " " + "x" * 200})),
        (4, 2, "Senior Manager", "Galway, Ireland", 4, 11, None, 0, "years", 0, 0,
         "2026-12-03", '{"id": "p4"}'),
        (5, 1, "Site Reliability Engineer", "Cork, Ireland", 4, 12, None, 1, None, 0, 1,
         "2026-12-03", '{"id": "p5"}'),
        (6, 1, "Support Engineer", "Dublin, Ireland", 3, 3, 4, 1, None, 0, 0,
         "2026-12-02", '{"id": "p6"}'),
        # Open, last seen by run 2: unseen for 10 runs.
        (7, 2, "QA Engineer", "Remote", 2, 2, None, 1, None, 1, 0, "2026-12-01",
         '{"id": "p7"}'),
        (8, 1, "Frontend Developer", "Dublin, Ireland", 12, 12, None, 1, None, 0, 0,
         "2026-12-11", '{"id": "p8"}'),
    ]:
        (pid, emp, title, location, first, last, closed, workable, blocked, remote,
         hybrid, published, raw) = row
        x("INSERT INTO posting (id, employer_id, title, title_norm, location, "
          "location_norm, url, published_at, first_seen_run, last_seen_run, closed_run, "
          "workable, blocked_by, is_remote, is_hybrid, raw) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (pid, emp, title, title.lower(), location, location.lower(),
           f"https://jobs.example.invalid/{pid}", published, first, last, closed,
           workable, blocked, remote, hybrid, raw))
    for row in [
        (3, "remote-eu", "fit", "info", "EU", "Open to the EU", "rules"),
        (3, "years-ok", "fit", "positive", None, "Years within the profile", "rules"),
        # Sorts first by rule_id alone, second by severity then rule_id: the label
        # order is the web interface's, and a reordered query shows in the goldens.
        (3, "a-remote", "fit", "positive", None, "Remote work accepted", "rules"),
        (4, "years", "block", "blocking", "10", "Asks for 10 years", "rules"),
    ]:
        x("INSERT INTO label (posting_id, rule_id, kind, severity, value, explain, "
          "produced_by, confidence, created_at) VALUES (?,?,?,?,?,?,?,NULL,?)",
          row + (_t(4, 6, 5),))
    for pid, place in [(1, "Dublin"), (1, "Ireland"), (3, "Galway"), (3, "Ireland"),
                       (5, "Cork")]:
        x("INSERT INTO posting_place (posting_id, place) VALUES (?,?)", (pid, place))
    for pid, term, have in [(3, "python", 1), (3, "aws", 1), (3, "go", 0),
                            (5, "linux", 1)]:
        x("INSERT INTO posting_skill (posting_id, term, have) VALUES (?,?,?)",
          (pid, term, have))
    x("INSERT INTO triage (posting_id, state, note, decided_at) VALUES "
      "(3, 'applied', 'sent through the form', ?)", (_t(6, 10),))
    x("INSERT INTO triage_event (posting_id, state, note, at, source) VALUES "
      "(3, 'interested', NULL, ?, 'human')", (_t(5, 9),))
    x("INSERT INTO triage_event (posting_id, state, note, at, source) VALUES "
      "(3, 'applied', 'sent through the form', ?, 'human')", (_t(6, 10),))
    # Run 2's sighting of posting 7 makes source 3 established by run 4: without a
    # sighting from an earlier run it was seeding there, and a rebuilt run 4 would
    # file its postings as seeded rather than new.
    for run_id, source_id, pid, key in [(2, 3, 7, "job-7"), (4, 3, 3, "job-3"),
                                        (11, 3, 3, "job-3"), (4, 3, 4, "job-4")]:
        x("INSERT INTO sighting (run_id, source_id, posting_id, platform_key, "
          "content_hash) VALUES (?,?,?,?,?)", (run_id, source_id, pid, key, f"h{pid}"))
    x("INSERT INTO posting_text (posting_id, text, origin, stored_at) VALUES "
      "(3, 'Backend Developer at Fictional Labs. Python wanted.', 'first-sight', ?)",
      (_t(4, 6, 5),))
    conn.commit()
    conn.close()
    # Run 3's digest waits in the outbox.
    outbox.write(path, 3, "Vedetta: 0 new", "Nothing new.\n")


@pytest.fixture()
def db(tmp_path, clock):
    path = tmp_path / "runtime" / "vedetta.db"
    _build(path)
    return path


# Each golden: (file, verb, arguments).
CALLS = {
    "runs": ("runs", (), {}),
    "run": ("run", (4,), {}),
    "sources": ("sources", (), {}),
    "source": ("source", (2,), {}),
    "postings": ("postings", (), {}),
    "posting": ("posting", (3,), {}),
    "posting-text": ("posting", (3,), {"text": True}),
}

# Every call the tests make, for the checks that range over all of them.
EVERY_CALL = list(CALLS.values()) + [
    ("postings", (), {"selection": {"scope": "all", "state": "all"}}),
    ("postings", (), {"selection": {"scope": "all", "state": "all"}, "limit": 2,
                      "before": 5}),
    ("runs", (), {"limit": 3, "before": 10}),
    ("source", (1,), {"polls": 2}),
]


def _call(db, verb, args, kwargs):
    return getattr(reads, verb)(db, *args, **kwargs)


def _text(data) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


# --- golden files: one per verb ---


@pytest.mark.parametrize("name", sorted(CALLS))
def test_each_verb_answers_its_golden_file(db, name):
    verb, args, kwargs = CALLS[name]
    got = _text(_call(db, verb, args, kwargs))
    path = os.path.join(GOLDEN, f"{name}.json")
    if os.environ.get("VEDETTA_API_GOLDEN_WRITE") == "1":
        os.makedirs(GOLDEN, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(got)
        pytest.fail(f"rewrote {path}: review the diff, then run without "
                    f"VEDETTA_API_GOLDEN_WRITE")
    with open(path, encoding="utf-8") as handle:
        want = handle.read()
    assert got == want, f"{name}: the answer no longer matches {path}"


def test_the_golden_files_are_the_ones_the_tests_name():
    """No stray golden file that nothing checks, and none missing: the first
    half's (`CALLS`) and the second's (`CALLS_2`, further down)."""
    assert not set(CALLS) & set(CALLS_2)
    assert sorted(os.listdir(GOLDEN)) == sorted(
        f"{n}.json" for n in list(CALLS) + list(CALLS_2))


# --- raw is never answered ---


def test_raw_never_appears_in_any_answer(db):
    import sqlite3
    check = sqlite3.connect(db)
    stored = check.execute("SELECT raw FROM posting WHERE id = 3").fetchone()[0]
    check.close()
    assert RAW_MARKER in stored            # the fixture does carry a raw payload
    for verb, args, kwargs in EVERY_CALL:
        text = _text(_call(db, verb, args, kwargs))
        assert '"raw"' not in text, f"{verb} {args} {kwargs} answers a raw key"
        assert RAW_MARKER not in text, f"{verb} {args} {kwargs} answers raw content"


# --- the cursor ---


def _pages(fetch, key):
    """Every page, following `next_before`, with a bound so a cursor that does not
    move fails instead of looping."""
    pages, before = [], None
    for _ in range(20):
        answer = fetch(before)
        pages.append([item["id"] for item in answer[key]])
        before = answer["next_before"]
        if before is None:
            return pages
    pytest.fail(f"the cursor never ended: {pages}")


def test_the_postings_cursor_is_stable(db):
    selection = {"scope": "all", "state": "all"}
    whole = reads.postings(db, selection=selection, limit=reads.MAX_LIMIT)
    whole_ids = [p["id"] for p in whole["postings"]]
    assert whole_ids == [8, 7, 6, 5, 4, 3, 2, 1] and whole["next_before"] is None
    pages = _pages(lambda before: reads.postings(db, selection=selection, limit=3,
                                                 before=before), "postings")
    assert len(pages) >= 3, pages                    # paged more than twice
    joined = [i for page in pages for i in page]
    assert joined == whole_ids, f"pages {pages} against one page {whole_ids}"
    assert len(set(joined)) == len(joined)
    # The same call twice gives the same page.
    again = reads.postings(db, selection=selection, limit=3, before=pages[0][-1])
    assert [p["id"] for p in again["postings"]] == pages[1]
    assert whole["total"] == 8


def test_the_postings_cursor_holds_under_a_selection(db):
    whole = [p["id"] for p in reads.postings(db, limit=reads.MAX_LIMIT)["postings"]]
    pages = _pages(lambda before: reads.postings(db, limit=2, before=before),
                   "postings")
    assert [i for page in pages for i in page] == whole == [8, 7, 5, 3, 2, 1]


def test_the_runs_cursor_is_stable(db):
    whole = [r["id"] for r in reads.runs(db, limit=reads.MAX_LIMIT)["runs"]]
    assert whole == list(range(12, 0, -1))
    pages = _pages(lambda before: reads.runs(db, limit=5, before=before), "runs")
    assert [i for page in pages for i in page] == whole
    assert pages == [[12, 11, 10, 9, 8], [7, 6, 5, 4, 3], [2, 1]]


# --- run ID lists every poll ---


def test_run_lists_its_error_and_partial_polls(db):
    answer = reads.run(db, 4)
    by_source = {p["source_id"]: p for p in answer["polls"]}
    assert [p["outcome"] for p in answer["polls"]] == ["ok", "error", "partial"]
    assert by_source[2]["outcome"] == "error"
    assert NO_ADAPTER in by_source[2]["error"]
    assert by_source[3]["outcome"] == "partial"
    assert by_source[3]["note"] == "the listing changed while it was paged"
    assert answer["snapshot"]["outcomes"] == {"ok": 1, "error": 1, "partial": 1}


# --- sources: the missing adapter, and the unwatched employer ---


def test_sources_flags_a_platform_with_no_adapter_and_lists_the_unwatched(db):
    answer = reads.sources(db)
    flags = {s["id"]: s["has_adapter"] for s in answer["sources"]}
    assert flags == {1: True, 2: False, 3: True, 4: True, 5: True, 6: True}
    assert [u["display_name"] for u in answer["unwatched"]] == ["Nowhere Works"]
    by_id = {s["id"]: s for s in answer["sources"]}
    assert by_id[2]["silence"]["silent"] is True and by_id[2]["silence"]["runs"] == 11
    assert by_id[1]["silence"] == {"runs": 0, "last_ok_run": 12, "error": None,
                                   "note": None, "silent": False}
    assert by_id[4]["polled"] is False and by_id[4]["silence"] is None
    assert by_id[2]["params"] == {"board": "main"}


# --- runs: the interrupted rule and the digest state ---


def test_a_running_run_reads_interrupted_only_after_ten_minutes(db, clock):
    assert {r["id"]: r["state"] for r in reads.runs(db)["runs"]}[12] == "interrupted"
    clock.at = datetime(2026, 12, 12, 6, 14, tzinfo=timezone.utc)   # 9 min after
    assert {r["id"]: r["state"] for r in reads.runs(db)["runs"]}[12] == "running"


def test_the_digest_state_is_the_classification_of_digest_status(db):
    """Every finished run's digest state and counts, against `status.finished_runs`
    read whole: the per-page counts of `runs` cannot drift from it."""
    conn = core.open_ro(db)
    try:
        expected = {r["id"]: (reads.DIGEST_STATES[digest_status.classify(
                                  r, digest_status.queued_runs(db))],
                              r["first_seen"], r["workable"])
                    for r in digest_status.finished_runs(conn)}
    finally:
        conn.close()
    answered = {r["id"]: (r["digest"], r["first_seen"], r["workable"])
                for r in reads.runs(db)["runs"] if r["state"] == "finished"}
    assert answered == expected
    states = {r["id"]: r["digest"] for r in reads.runs(db)["runs"]}
    assert states[11] is None and states[12] is None


DIGEST_IDENTIFIERS = {
    # The display label of `digest.status` -> the identifier `runs` answers
    # (operator, 2026-12-15). Written out here, not read from `reads`, so a wrong
    # entry in `reads.DIGEST_STATES` cannot agree with itself.
    "sent": "sent",
    "queued": "queued",
    "seeded, by design": "seeded",
    "NEVER REPORTED": "never_reported",
    "nothing to report": "nothing_to_report",
}


def test_the_digest_state_is_answered_as_a_stable_identifier(db):
    """Runs 1-5 of the fixture are the five states, one each."""
    states = {r["id"]: r["digest"] for r in reads.runs(db)["runs"]}
    assert (states[1], states[2], states[3], states[4], states[5]) == (
        "seeded", "sent", "queued", "never_reported", "nothing_to_report")
    assert reads.DIGEST_STATES == DIGEST_IDENTIFIERS
    # The labels themselves are the ones `vedetta digest --list` prints, unchanged.
    assert set(reads.DIGEST_STATES) == {
        digest_status.SENT, digest_status.QUEUED, digest_status.SEEDED,
        digest_status.NEVER_REPORTED, digest_status.NOTHING_TO_REPORT}


def test_the_contract_records_the_digest_identifiers():
    match = re.search(r"the digest states are ((?:`[a-z_]+`(?:,\s+|\s+and\s+)?)+)",
                      _section_6())
    assert match, "section 6 does not list the digest states"
    assert re.findall(r"`([a-z_]+)`", match.group(1)) == list(
        DIGEST_IDENTIFIERS.values())


# --- posting ID: the text only when asked for ---


def test_posting_answers_its_text_only_with_text(db):
    plain = reads.posting(db, 3)
    assert "text" not in plain
    assert plain["text_origin"]["origin"] == "first-sight"
    full = reads.posting(db, 3, text=True)
    assert full["text"] == "Backend Developer at Fictional Labs. Python wanted."
    assert reads.posting(db, 1, text=True)["text"] is None


# --- not found, and arguments refused ---


@pytest.mark.parametrize("verb", ["run", "source", "posting"])
def test_an_id_that_does_not_exist_is_not_found(db, verb):
    with pytest.raises(core.ApiError) as raised:
        getattr(reads, verb)(db, 999)
    assert raised.value.code == "not_found"


@pytest.mark.parametrize("verb, kwargs", [
    ("runs", {"limit": 0}),
    ("runs", {"limit": reads.MAX_LIMIT + 1}),
    ("runs", {"before": 0}),
    ("postings", {"limit": True}),
    ("postings", {"selection": {"scope": "workabel"}}),
    ("postings", {"selection": {"colour": ["red"]}}),
    ("postings", {"selection": {"mode": ["underwater"]}}),
])
def test_an_argument_outside_the_verb_is_a_bad_request(db, verb, kwargs):
    with pytest.raises(core.ApiError) as raised:
        getattr(reads, verb)(db, **kwargs)
    assert raised.value.code == "bad_request"


def test_a_missing_database_is_database_missing_for_every_verb(tmp_path):
    missing = tmp_path / "nowhere" / "vedetta.db"
    for verb, args, kwargs in EVERY_CALL:
        with pytest.raises(core.ApiError) as raised:
            _call(missing, verb, args, kwargs)
        assert raised.value.code == "database_missing", verb
    assert not (tmp_path / "nowhere").exists()


# --- only open_ro opens the database ---


@pytest.mark.parametrize("call", EVERY_CALL, ids=lambda c: f"{c[0]}{c[1]}{c[2]}")
def test_every_verb_opens_the_database_only_through_open_ro(db, monkeypatch, call):
    verb, args, kwargs = call
    seen = _opens_on(monkeypatch, db)
    _call(db, verb, args, kwargs)
    plain = [s for s in seen if s[0] != "sqlite3.connect"]
    assert plain == [], f"{verb}: a plain open of the database: {plain}"
    connects = [s for s in seen if s[0] == "sqlite3.connect"]
    assert len(connects) == 1, f"{verb}: {len(connects)} connections: {connects}"
    _, cargs, ckwargs = connects[0]
    uri = cargs[0] if cargs else ckwargs.get("database")
    assert ckwargs.get("uri") is True and str(uri).startswith("file:"), \
        f"{verb}: not opened through open_ro: {cargs} {ckwargs}"
    assert "mode=ro" in str(uri).partition("?")[2].split("&"), f"{verb}: {uri}"


# --- what the contract records ---


def _section_6():
    with open(CONTRACT, encoding="utf-8") as handle:
        text = handle.read()
    start = text.index("\n## 6. ")
    return text[start:text.index("\n## 7. ", start)]


def test_the_contract_records_the_limits_the_code_applies():
    match = re.search(r"default (\d+), largest (\d+)", _section_6())
    assert match, "section 6 does not record the default and largest --limit"
    assert (int(match.group(1)), int(match.group(2))) == (reads.DEFAULT_LIMIT,
                                                          reads.MAX_LIMIT)


def test_the_contract_records_the_selection_fields():
    match = re.search(r"selection fields are ((?:`[a-z_]+`(?:,\s+|\s+and\s+)?)+)",
                      _section_6())
    assert match, "section 6 does not list the selection fields"
    assert tuple(re.findall(r"`([a-z_]+)`", match.group(1))) == reads.SELECTION_FIELDS


DOC_ROW = {"posting-text": "posting --text",
           "config-check-profile": "config-check profile",
           "config-check-settings": "config-check settings"}


@pytest.mark.parametrize("name", sorted(CALLS))
def test_the_contract_records_the_keys_of_each_golden(name):
    """Section 6's table of keys, against the golden files: the top-level keys of
    `data`, then the keys of each entry for a list or object of objects. The
    second half's goldens are checked the same way, further down."""
    _check_recorded_keys(name)


def _check_recorded_keys(name):
    table = _section_6().split("\n### The keys of `data`\n", 1)[1]
    rows = dict(re.findall(r"^\| `([a-z -]+)` \| (.+?) \|$", table, re.MULTILINE))
    row = DOC_ROW.get(name, name)
    assert row in rows, f"section 6 records no keys for {row}"
    with open(os.path.join(GOLDEN, f"{name}.json"), encoding="utf-8") as handle:
        golden = json.load(handle)
    recorded = {}
    for part in rows[row].split("; "):
        head, _, keys = part.partition(": ")
        recorded[head.strip("`")] = sorted(re.findall(r"`([a-z_]+)`", keys))
    assert recorded.pop("data") == sorted(golden)
    for field, keys in recorded.items():
        # `effect.lost`: the entries of `lost` inside `effect`.
        value = golden
        for step in field.split("."):
            value = value[step]
        assert value, f"{name}.{field} is empty in the golden: its keys go unchecked"
        item = value[0] if isinstance(value, list) else value
        assert sorted(item) == keys, f"{name}.{field}"


# --- --polls, and the default limit ---


def test_source_answers_exactly_the_polls_asked_for_newest_first(db):
    """Source 2 was polled by runs 1 to 11."""
    answer = reads.source(db, 2, polls=3)
    assert [p["run_id"] for p in answer["polls"]] == [11, 10, 9]


def test_the_default_limit_is_fifty(tmp_path, clock):
    """More runs than the default page: with no `--limit`, exactly 50, newest first."""
    path = tmp_path / "many.db"
    conn = db_mod.connect(path)
    for run_id in range(1, reads.MAX_LIMIT // 2 + 6):          # 105 runs
        conn.execute("INSERT INTO run (id, started_at, finished_at, trigger, seeding, "
                     "state) VALUES (?, ?, ?, 'cron', 0, 'finished')",
                     (run_id, _t(1), _t(1, 6, 10)))
    conn.commit()
    conn.close()
    answer = reads.runs(path)
    assert [r["id"] for r in answer["runs"]] == list(range(105, 55, -1))
    assert answer["next_before"] == 56


@pytest.mark.parametrize("verb, args, key", [
    ("runs", (), "runs"),
    ("postings", (), "postings"),
    ("source", (2,), "polls"),
])
def test_each_verb_with_a_limit_applies_the_default_when_none_is_given(
        db, monkeypatch, verb, args, key):
    """With the default made 2, each verb answers 2 entries when given no limit."""
    monkeypatch.setattr(reads, "DEFAULT_LIMIT", 2)
    assert len(getattr(reads, verb)(db, *args)[key]) == 2


# --- postings against the web interface's own page ---


# `facets.page` answers `p.*`; `postings` answers all of it but these.
_NOT_ANSWERED = ("raw", "title_norm", "location_norm")
_FLAGS = ("workable", "is_remote", "is_hybrid", "is_pipeline", "unseen",
          "no_route")

PARITY_SELECTIONS = [
    {},
    {"scope": "all", "state": "all"},
    {"state": "closed"},
    {"unseen": True, "scope": "all"},
    {"place": ["Ireland"]},
    {"triage": ["applied"]},
    {"label": ["years"], "scope": "all"},
]


@pytest.mark.parametrize("selection", PARITY_SELECTIONS, ids=lambda s: json.dumps(s))
def test_postings_answers_what_the_web_interface_pages(db, selection):
    """The same postings, in the same order, with the same fields and values as
    `facets.page`, minus what is never answered, and 0/1 flags as true/false. Compared
    serialised, so `1` against `true` fails."""
    conn = core.open_ro(db)
    try:
        page = facets.page(conn, facets.Selection(**selection), limit=reads.MAX_LIMIT)
    finally:
        conn.close()
    assert page, f"the fixture selects nothing for {selection}: the test would be vacuous"
    expected = []
    for row in page:
        row = {k: v for k, v in row.items() if k not in _NOT_ANSWERED}
        for flag in _FLAGS:
            row[flag] = None if row[flag] is None else bool(row[flag])
        expected.append(row)
    answered = reads.postings(db, selection=selection, limit=reads.MAX_LIMIT)
    assert answered["next_before"] is None
    assert [p["id"] for p in answered["postings"]] == [p["id"] for p in expected]
    assert _text(answered["postings"]) == _text(expected)


# =====================================================================================
# Second half: `outbox`, `outbox-show`, `digest-preview`, `config`, `config-check`,
# `dedupe-report`, `backfill-report`, `check`.
#
# The fixture is the first half's, plus: two Greenhouse postings for the backfill
# (one whose `raw` is a readable job carrying RAW_MARKER, one whose `raw` was cut),
# a pair of postings that are one opening in two languages for the dedupe, an open
# posting in a country the shipped profile excludes for `config-check`, run 3's
# digest queued 30 hours before the frozen clock, and a configuration directory
# with the four editable files. The live profile, rules and settings are copies of
# the shipped examples, and so are the four `.example.yaml` files beside them. The
# live watchlist is written here: the shipped one is the user's to replace, which a
# golden file must not depend on (ADR-0013).
# =====================================================================================

import builtins
import dataclasses
import io
import shutil
import socket
import sqlite3
from types import SimpleNamespace

import yaml

from vedetta import backfill as backfill_mod
from vedetta import cli
from vedetta import configstore
from vedetta import dedupe as dedupe_mod

EXAMPLES = os.path.join(ROOT, "config")
QUEUED_AT = datetime(2026, 12, 14, 6, 0, 0, tzinfo=timezone.utc)   # 30 h before NOW

FICTIONAL_WATCHLIST = """\
# A fictional watchlist for the tests of the agent interface.
employers:
  - key: example-corp
    display_name: Example Corp
    careers_url: https://example-corp.invalid/careers
    sources:
      - platform: greenhouse
        identifier: examplecorp
        verified_on: 2026-11-01
"""

# A rule the shipped rules do not have, so that `config-check rules` predicts on
# this rule alone: one open title in the fixture matches it ("QA Engineer").
ADDED_RULE = {"id": "cluster-quality", "field": "title", "kind": "cluster",
              "severity": "positive", "explain": "quality engineering",
              "when": [r"(?i)\bqa\b"]}


def _extend(path):
    """The second half's rows, added to the first half's fixture."""
    conn = db_mod.connect(path)
    x = conn.execute
    for row in [
        # id, employer, title, location, first, url, raw
        (9, 1, "Cloud Engineer", "Dublin, Ireland", 9,
         "https://jobs.example.invalid/9",
         json.dumps({"title": "Cloud Engineer", "location": {"name": "Dublin, Ireland"},
                     "content": "&lt;p&gt;Cloud work. " + RAW_MARKER + "&lt;/p&gt;"})),
        # Cut by an older run: not readable JSON.
        (10, 1, "Network Engineer", "Cork, Ireland", 9,
         "https://jobs.example.invalid/10", '{"title": "Network Eng'),
        # One opening in two languages: the same job id in the URL, with a language
        # marker tacked on, and the city written in each language.
        (11, 2, "Data Engineer", "Galway, Ireland", 9,
         "https://jobs.example.invalid/en-gb/job/FICT4630519EXTERNALENGLOBAL/Data-Engineer",
         '{"id": "p11"}'),
        (12, 2, "Data Engineer", "Galway, Irlande", 10,
         "https://jobs.example.invalid/fr-fr/job/FICT4630519EXTERNALFRFR/Data-Engineer",
         '{"id": "p12"}'),
    ]:
        pid, emp, title, location, first, url, raw = row
        x("INSERT INTO posting (id, employer_id, title, title_norm, location, "
          "location_norm, url, published_at, first_seen_run, last_seen_run, "
          "workable, is_remote, is_hybrid, raw) VALUES (?,?,?,?,?,?,?,?,?,12,1,0,0,?)",
          (pid, emp, title, title.lower(), location, location.lower(), url,
           "2026-12-09", first, raw))
    # Open, in a country the shipped profile excludes: not workable, so a candidate
    # profile can make it workable (`gained` of `config-check profile`).
    x("INSERT INTO posting (id, employer_id, title, title_norm, location, "
      "location_norm, url, published_at, first_seen_run, last_seen_run, workable, "
      "blocked_by, is_remote, is_hybrid, raw) "
      "VALUES (13, 2, 'Mobile Developer', 'mobile developer', 'Toronto, Canada', "
      "'toronto, canada', 'https://jobs.example.invalid/13', '2026-12-10', 10, 12, "
      "0, 'Outside the locations you accept', 0, 0, '{\"id\": \"p13\"}')")
    for pid in (9, 10):
        x("INSERT INTO sighting (run_id, source_id, posting_id, platform_key, "
          "content_hash) VALUES (9, 1, ?, ?, ?)", (pid, f"gh-{pid}", f"h{pid}"))
    conn.commit()
    conn.close()


def _config_dir(directory):
    directory.mkdir()
    for name in configstore.EDITABLE:
        shutil.copy(os.path.join(EXAMPLES, f"{name}.example.yaml"),
                    directory / f"{name}.example.yaml")
    for name in ("profile", "rules", "settings"):
        shutil.copy(os.path.join(EXAMPLES, f"{name}.example.yaml"),
                    directory / f"{name}.yaml")
    (directory / "watchlist.yaml").write_text(FICTIONAL_WATCHLIST, encoding="utf-8")
    return directory


def _make_env(root):
    """The second half's fixture under `root`, laid out as the command line expects
    it: `root/runtime/vedetta.db` (the shipped settings' `database`) and
    `root/config`."""
    path = root / "runtime" / "vedetta.db"
    _build(path)
    _extend(path)
    queued = outbox.directory(path) / "run-3.txt"
    stamp = QUEUED_AT.timestamp()
    os.utime(queued, (stamp, stamp))
    return SimpleNamespace(root=root, db=path, config=_config_dir(root / "config"))


@pytest.fixture()
def env(tmp_path, clock):
    return _make_env(tmp_path)


def _candidates(env) -> dict:
    """A candidate text for each file that would save, and one that would not."""
    def live(name):
        return (env.config / f"{name}.yaml").read_text(encoding="utf-8")

    # Ireland moved from preferred to excluded, Dublin kept preferred: the
    # fixture's postings elsewhere in Ireland stop being workable (`lost`). Canada
    # moved from excluded to acceptable: the posting in Toronto becomes workable
    # (`gained`).
    profile = yaml.safe_load(live("profile"))
    profile["locations"]["preferred"] = ["Dublin"]
    profile["locations"]["excluded"] = [
        place for place in profile["locations"]["excluded"] if place != "Canada"
    ] + ["Ireland"]
    profile["locations"]["acceptable"] = profile["locations"]["acceptable"] + ["Canada"]
    rules = yaml.safe_load(live("rules"))
    rules["rules"] = rules["rules"] + [ADDED_RULE]
    settings = yaml.safe_load(live("settings"))
    settings["digest"]["subject_prefix"] = "Watch"
    watchlist = yaml.safe_load(live("watchlist"))
    watchlist["employers"].append({"key": "fictional-labs",
                                   "display_name": "Fictional Labs"})
    return {
        "profile": yaml.safe_dump(profile, sort_keys=False),
        "rules": yaml.safe_dump(rules, sort_keys=False),
        "settings": yaml.safe_dump(settings, sort_keys=False),
        "watchlist": yaml.safe_dump(watchlist, sort_keys=False),
        # The web interface's own example of a key nothing reads.
        "refused": "location:\n  acceptable: [Ireland]\n",
    }


class _Arg:
    """A placeholder in a call, resolved against the fixture when the call is made."""

    def __init__(self, kind, name=None):
        self.kind, self.name = kind, name

    def __repr__(self):
        return f"<{self.kind}{' ' + self.name if self.name else ''}>"


DB = _Arg("db")
CFG = _Arg("config")


def CANDIDATE(name):
    return _Arg("candidate", name)


def _resolve(env, value):
    if isinstance(value, _Arg):
        if value.kind == "db":
            return env.db
        if value.kind == "config":
            return env.config
        return _candidates(env)[value.name]
    return value


def _call_2(env, verb, args, kwargs):
    return getattr(reads, verb)(*[_resolve(env, a) for a in args],
                                **{k: _resolve(env, v) for k, v in kwargs.items()})


# Each golden of the second half: (file, verb, arguments).
CALLS_2 = {
    "outbox": ("outbox", (DB,), {}),
    "outbox-show": ("outbox_show", (DB, 3), {}),
    "digest-preview": ("digest_preview", (DB, CFG, 4), {}),
    "config": ("config", (CFG, "watchlist"), {}),
    "config-check": ("config_check", (DB, CFG, "rules", CANDIDATE("rules")), {}),
    # The effect of the two other files that predict something: `lost`, `gained`
    # and `changes` are not empty, so their entries' keys are held too.
    "config-check-profile": ("config_check",
                             (DB, CFG, "profile", CANDIDATE("profile")), {}),
    "config-check-settings": ("config_check",
                              (DB, CFG, "settings", CANDIDATE("settings")), {}),
    "dedupe-report": ("dedupe_report", (DB,), {}),
    "backfill-report": ("backfill_report", (DB,), {}),
    "check": ("check", (DB,), {}),
}

# Every call of the second half, and how many database connections each makes.
EVERY_CALL_2 = [
    (("outbox", (DB,), {}), 0),
    (("outbox_show", (DB, 3), {}), 0),
    (("digest_preview", (DB, CFG, 4), {}), 1),
    (("digest_preview", (DB, CFG, 1), {}), 1),          # a seeding run
    (("config", (CFG, "watchlist"), {}), 0),
    (("config", (CFG, "profile"), {"example": True}), 0),
    (("config_check", (DB, CFG, "profile", CANDIDATE("profile")), {}), 1),
    (("config_check", (DB, CFG, "rules", CANDIDATE("rules")), {}), 1),
    (("config_check", (DB, CFG, "settings", CANDIDATE("settings")), {}), 0),
    (("config_check", (DB, CFG, "watchlist", CANDIDATE("watchlist")), {}), 0),
    (("config_check", (DB, CFG, "profile", CANDIDATE("refused")), {}), 0),
    (("dedupe_report", (DB,), {}), 1),
    (("backfill_report", (DB,), {}), 1),
    (("check", (DB,), {}), 1),
]


def _ids(item):
    (verb, args, kwargs), _ = item
    return f"{verb}{args}{kwargs}"


# --- golden files: one per verb ---


@pytest.mark.parametrize("name", sorted(CALLS_2))
def test_each_second_half_verb_answers_its_golden_file(env, name):
    verb, args, kwargs = CALLS_2[name]
    got = _text(_call_2(env, verb, args, kwargs))
    path = os.path.join(GOLDEN, f"{name}.json")
    if os.environ.get("VEDETTA_API_GOLDEN_WRITE") == "1":
        os.makedirs(GOLDEN, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(got)
        pytest.fail(f"rewrote {path}: review the diff, then run without "
                    f"VEDETTA_API_GOLDEN_WRITE")
    with open(path, encoding="utf-8") as handle:
        want = handle.read()
    assert got == want, f"{name}: the answer no longer matches {path}"


@pytest.mark.parametrize("name", sorted(CALLS_2))
def test_the_contract_records_the_keys_of_each_second_half_golden(name):
    _check_recorded_keys(name)


# --- read-only: the whole tree, the outbox, the configuration directory ---


def _tree(root, skip=("-shm",)):
    """Every file and directory under `root`: name, size, mtime. SQLite's shared
    memory index (`-shm`) is left out: a reader writes its read marks there, which
    is not a write of the database. A write would show in the database or `-wal`."""
    found = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            full = os.path.join(folder, name)
            if name.endswith(skip):
                continue
            info = os.stat(full)
            found[os.path.relpath(full, root)] = (
                None if name in dirs else info.st_size, info.st_mtime_ns)
    return found


def _contents(directory):
    return {name: (directory / name).read_bytes()
            for name in sorted(os.listdir(directory))}


@pytest.mark.parametrize("item", EVERY_CALL_2, ids=_ids)
def test_no_second_half_verb_changes_anything_on_disk(env, item):
    """Nothing under the fixture's root changes: the database, its `-wal`, the
    outbox, the configuration directory. One read first, so the `-wal` and `-shm`
    a read-only open may leave beside a WAL database exist before the snapshot."""
    reads.check(env.db)
    candidates = _candidates(env)            # read before the snapshot
    (verb, args, kwargs), _ = item
    before = _tree(env.root)
    config_files = _contents(env.config)
    getattr(reads, verb)(*[candidates[a.name] if isinstance(a, _Arg)
                           and a.kind == "candidate" else _resolve(env, a)
                           for a in args], **kwargs)
    assert _tree(env.root) == before
    assert _contents(env.config) == config_files


def test_digest_preview_queues_nothing(env):
    """The outbox holds run 3's digest only, byte for byte, before and after a
    preview of run 4, whose digest was never queued."""
    box = outbox.directory(env.db)
    before = (_tree(box), _contents(box))
    assert sorted(before[1]) == ["run-3.txt"]
    answer = reads.digest_preview(env.db, env.config, 4)
    assert answer["run_id"] == 4
    assert (_tree(box), _contents(box)) == before
    assert [p.run_id for p in outbox.pending(env.db)] == [3]


def _writes_under(monkeypatch, directory):
    """Every open in a write mode of a file under `directory`, made from here on:
    `open` with `w`, `a`, `x` or `+`, and `os.open` with a write or create flag."""
    seen = []
    target = os.path.normcase(os.path.abspath(directory))
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def under(file):
        if not isinstance(file, (str, os.PathLike)):
            return False
        name = os.path.normcase(os.path.abspath(os.fspath(file)))
        return name == target or name.startswith(target + os.sep)

    def watch_open(kind, real):
        def wrapper(file, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if under(file) and any(c in str(mode) for c in "wax+"):
                seen.append((kind, os.fspath(file), mode))
            return real(file, *args, **kwargs)
        return wrapper

    real_os_open = os.open

    def os_open(file, flags, *args, **kwargs):
        if under(file) and flags & write_flags:
            seen.append(("os.open", os.fspath(file), flags))
        return real_os_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", watch_open("open", builtins.open))
    monkeypatch.setattr(io, "open", watch_open("io.open", io.open))
    monkeypatch.setattr(os, "open", os_open)
    return seen


@pytest.mark.parametrize("name", ["profile", "rules", "settings", "watchlist",
                                  "refused"])
def test_config_check_saves_nothing(env, monkeypatch, name):
    """The configuration directory's tree (names, sizes, mtimes) and its contents
    are the same after a check, and no configuration file was opened to write."""
    text = _candidates(env)[name]
    file = "profile" if name == "refused" else name
    before = _tree(env.config)
    contents = _contents(env.config)
    seen = _writes_under(monkeypatch, env.config)
    answer = reads.config_check(env.db, env.config, file, text)
    monkeypatch.undo()
    assert answer["would_save"] is (name != "refused")
    assert _tree(env.config) == before
    assert _contents(env.config) == contents
    assert seen == [], f"config-check opened a configuration file to write: {seen}"


def test_the_write_watcher_sees_the_real_save(env, monkeypatch):
    """The watcher above is not blind: the save the check must not make is seen."""
    seen = _writes_under(monkeypatch, env.config)
    configstore.save(env.config, "settings", _candidates(env)["settings"], None)
    monkeypatch.undo()
    assert seen, "the write watcher saw nothing of a real save"


# --- only open_ro opens the database, and nothing reaches the network ---


@pytest.mark.parametrize("item", EVERY_CALL_2, ids=_ids)
def test_every_second_half_verb_opens_the_database_only_through_open_ro(
        env, monkeypatch, item):
    (verb, args, kwargs), connections = item
    resolved = [_resolve(env, a) for a in args]
    seen = _opens_on(monkeypatch, env.db)
    getattr(reads, verb)(*resolved, **kwargs)
    monkeypatch.undo()
    plain = [s for s in seen if s[0] != "sqlite3.connect"]
    assert plain == [], f"{verb}: a plain open of the database: {plain}"
    connects = [s for s in seen if s[0] == "sqlite3.connect"]
    assert len(connects) == connections, f"{verb}: {len(connects)} connections"
    for _, cargs, ckwargs in connects:
        uri = cargs[0] if cargs else ckwargs.get("database")
        assert ckwargs.get("uri") is True and str(uri).startswith("file:"), \
            f"{verb}: not opened through open_ro: {cargs} {ckwargs}"
        assert "mode=ro" in str(uri).partition("?")[2].split("&"), f"{verb}: {uri}"


def _no_network(monkeypatch):
    """Every way out to the network refused and recorded, so that a function that
    swallowed the refusal is still caught."""
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("the network is refused in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return attempts


@pytest.mark.parametrize("item", EVERY_CALL_2, ids=_ids)
def test_no_second_half_verb_reaches_the_network(env, monkeypatch, item):
    (verb, args, kwargs), _ = item
    resolved = [_resolve(env, a) for a in args]
    attempts = _no_network(monkeypatch)
    getattr(reads, verb)(*resolved, **kwargs)
    assert attempts == [], f"{verb} reached for the network: {attempts}"


def test_raw_never_appears_in_any_second_half_answer(env):
    stored = sqlite3.connect(env.db)
    raws = [r[0] for r in stored.execute("SELECT raw FROM posting WHERE id IN (3, 9)")]
    stored.close()
    assert all(RAW_MARKER in r for r in raws)        # the fixture does carry them
    for (verb, args, kwargs), _ in EVERY_CALL_2:
        text = _text(_call_2(env, verb, args, kwargs))
        assert '"raw"' not in text, f"{verb} {args} answers a raw key"
        assert RAW_MARKER not in text, f"{verb} {args} answers raw content"


# --- check: the URI, and db.check's answer ---


def test_check_answers_what_db_check_answers(env):
    assert reads.check(env.db) == db_mod.check(env.db)
    assert reads.check(env.db)["ok"] is True


def _traced_connects(monkeypatch):
    """Every statement SQLite runs, one list per connection opened from here on, in
    the order the connections were opened (`set_trace_callback`)."""
    traces = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        statements = []
        conn.set_trace_callback(statements.append)
        traces.append(statements)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return traces


def test_check_runs_the_statements_db_check_runs(env, monkeypatch):
    """The same SQL, not only the same answer: `PRAGMA integrity_check` answers `ok`
    on the fixture as `PRAGMA quick_check` does, so a changed query would pass the
    test above. `check` runs what `core.open_ro` runs on every open, then exactly
    what `db.check` runs."""
    traces = _traced_connects(monkeypatch)
    db_mod.check(env.db)
    core.open_ro(env.db).close()
    reads.check(env.db)
    monkeypatch.undo()
    db_check, open_ro, ours = traces
    assert any("quick_check" in s for s in db_check), db_check   # the trace works
    assert ours == open_ro + db_check, (ours, open_ro, db_check)


@pytest.mark.skipif(os.name == "nt", reason="Windows forbids `?` in a file name")
def test_check_reads_the_right_file_under_a_path_with_uri_characters(tmp_path):
    """A space, `?`, `#` and `%` in the directory. A bare `file:{path}?mode=ro`
    URI would cut the path at `?` and open (creating) another file, read-write: an
    empty database, which reports 0 objects. `check` goes through `core.open_ro`,
    which builds its URI with `db.ro_uri`."""
    normal = tmp_path / "normal" / "vedetta.db"
    db_mod.connect(normal).close()
    folder = tmp_path / "a b?c#d%41"
    folder.mkdir()
    odd = folder / "vedetta.db"
    db_mod.connect(odd).close()
    expected = reads.check(normal)
    reads.check(odd)                       # the -wal and -shm of a first read
    before = _tree(tmp_path)
    answer = reads.check(odd)
    assert answer == expected
    assert answer["ok"] is True and answer["objects"] > 0
    assert _tree(tmp_path) == before, "check created or changed a file"


def test_check_of_an_empty_file_is_not_ok(tmp_path):
    """Not ok either way, said differently: `vedetta check` answers a `reason`
    (section 6 records the difference)."""
    empty = tmp_path / "vedetta.db"
    empty.write_bytes(b"")
    assert reads.check(empty) == {"ok": False, "objects": 0, "quick_check": "ok"}
    assert db_mod.check(empty) == {"ok": False, "reason": "missing or empty"}


# --- outbox ---


def test_outbox_answers_the_ages_health_reports(env):
    answer = reads.outbox(env.db)
    assert answer["runs"] == [{"run": 3, "queued_hours": 30.0}]
    assert answer["stale"] is True and answer["oldest_queued_hours"] == 30.0
    state = outbox.outbox_state(env.db)
    assert {k: answer[k] for k in state} == state


def test_an_outbox_that_cannot_be_listed_answers_every_key(env, monkeypatch):
    def broken(db_path):
        raise PermissionError("example: the outbox cannot be listed")

    monkeypatch.setattr(outbox, "pending", broken)
    answer = reads.outbox(env.db)
    assert answer["readable"] is False and answer["stale"] is True
    assert "cannot be listed" in answer["error"]
    assert answer["queued"] is None and answer["runs"] is None
    monkeypatch.undo()
    assert sorted(answer) == sorted(reads.outbox(env.db))


@pytest.mark.parametrize("with_directory", [False, True])
def test_an_empty_outbox(tmp_path, clock, with_directory):
    """An existing database with nothing queued, its outbox directory not made yet
    or made and empty: `queued` 0, and nothing created."""
    path = tmp_path / "runtime" / "vedetta.db"
    db_mod.connect(path).close()
    if with_directory:
        outbox.directory(path).mkdir()
    assert outbox.directory(path).exists() is with_directory
    before = _tree(tmp_path)
    answer = reads.outbox(path)
    assert answer == {"readable": True, "error": None, "queued": 0,
                      "oldest_queued_hours": None,
                      "stale_after_hours": outbox.STALE_AFTER_HOURS,
                      "stale": False, "runs": []}
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("verb, args", [("outbox", ()), ("outbox_show", (3,))])
@pytest.mark.parametrize("layout", ["nothing", "an-outbox-and-no-database"])
def test_the_outbox_of_a_missing_database_is_database_missing(
        tmp_path, clock, verb, args, layout):
    """A runtime directory that is missing, or mapped to the wrong place, is never
    answered as a healthy empty outbox, nor are digests queued beside a database
    that is not there read: `database_missing`, and no file or directory created."""
    path = tmp_path / "runtime" / "vedetta.db"
    if layout == "an-outbox-and-no-database":
        outbox.write(path, 3, "Vedetta: 0 new", "Nothing new.\n")
    before = _tree(tmp_path)
    with pytest.raises(core.ApiError) as raised:
        getattr(reads, verb)(path, *args)
    assert raised.value.code == "database_missing", raised.value
    assert _tree(tmp_path) == before
    assert not path.exists()
    if layout == "nothing":
        assert not (tmp_path / "runtime").exists()


def test_outbox_show_answers_what_the_command_line_prints(env, capsys):
    answer = reads.outbox_show(env.db, 3)
    code = cli.main(["--root", str(env.root), "--config-dir", str(env.config),
                     "outbox", "--show", "3"])
    assert code == 0
    assert capsys.readouterr().out == f"{answer['subject']}\n\n{answer['body']}\n"


@pytest.mark.parametrize("run_id", [4, 999])
def test_outbox_show_of_a_run_with_nothing_queued_is_not_found(env, run_id):
    with pytest.raises(core.ApiError) as raised:
        reads.outbox_show(env.db, run_id)
    assert raised.value.code == "not_found"


# --- digest-preview: what `vedetta digest --run N --stdout` prints ---


@pytest.mark.parametrize("run_id", [1, 4, 9, 12])
def test_digest_preview_answers_what_digest_stdout_prints(env, tmp_path, capsys,
                                                          run_id):
    """Against the command line on a second fixture built the same way, so the
    command line's read-write open cannot touch the one the preview read."""
    answer = reads.digest_preview(env.db, env.config, run_id)
    other = _make_env(tmp_path / "other")
    code = cli.main(["--root", str(other.root), "--config-dir", str(other.config),
                     "digest", "--run", str(run_id), "--stdout"])
    assert code == 0
    assert capsys.readouterr().out == f"{answer['subject']}\n\n{answer['body']}\n"


def test_digest_preview_of_a_run_that_does_not_exist_is_not_found(env):
    with pytest.raises(core.ApiError) as raised:
        reads.digest_preview(env.db, env.config, 999)
    assert raised.value.code == "not_found"


# --- config ---


@pytest.mark.parametrize("name", list(reads.CONFIG_NAMES))
def test_config_example_answers_the_shipped_example(env, name):
    answer = reads.config(env.config, name, example=True)
    with open(os.path.join(EXAMPLES, f"{name}.example.yaml"), encoding="utf-8") as f:
        shipped = f.read()
    assert answer["text"] == shipped and answer["is_example"] is True
    assert answer["digest"] == configstore.read(env.config, name, True).digest
    live = reads.config(env.config, name)
    assert live["is_example"] is False and sorted(live) == sorted(answer)


@pytest.mark.parametrize("verb", ["config", "config-check"])
def test_the_agent_interface_never_answers_for_the_review_file(env, verb):
    """`review.yaml` is a file the web interface edits (`configstore.EDITABLE`) and
    never one the agent interface answers for, enabled or not (`CONFIG_NAMES` in
    `vedetta/api/reads.py`; docs/agent-interface.md, section 6): `config review`
    and `config-check review` are refused exactly as a name the interface
    has never heard of, and the refusal names the four files of section 6.

    A live `review.yaml` that enables the review is written first, so the refusal
    cannot come from there being no such file."""
    (env.config / "review.yaml").write_text("enabled: true\n", encoding="utf-8")
    text = "enabled: false\n"

    def ask(name):
        with pytest.raises(core.ApiError) as raised:
            if verb == "config":
                reads.config(env.config, name)
            else:
                reads.config_check(env.db, env.config, name, text)
        return raised.value

    review, unknown = ask("review"), ask("secrets")
    assert review.code == "bad_request" == unknown.code
    assert review.message == unknown.message == (
        "NAME must be one of profile, watchlist, rules, settings")
    assert "review" in configstore.EDITABLE, "the web interface's list moved"


def test_config_without_a_live_file_answers_the_example(env):
    (env.config / "settings.yaml").unlink()
    answer = reads.config(env.config, "settings")
    assert answer["is_example"] is True
    assert answer["text"] == (env.config / "settings.example.yaml").read_text(
        encoding="utf-8")


def test_the_config_digest_is_the_one_a_save_is_checked_against(env):
    """A save given the digest `config` answers goes through; given another, it is
    refused as a conflict. Made on a copy of the directory."""
    copy = env.root / "config-copy"
    shutil.copytree(env.config, copy)
    digest = reads.config(copy, "settings")["digest"]
    text = _candidates(env)["settings"]
    with pytest.raises(configstore.ConflictError):
        configstore.save(copy, "settings", text, "0" * 16)
    configstore.save(copy, "settings", text, digest)


# --- config-check: the web interface's Check ---


def _web_check(env, monkeypatch, name, text):
    """What the web interface's Check renders for `text`: its `check` report and
    its flashed messages, captured from the route itself."""
    from vedetta.web import app as app_module
    monkeypatch.setattr(app_module, "ROOT", env.root)
    monkeypatch.setattr(app_module, "CONFIG_DIR", env.config)
    rendered, flashed = [], []
    monkeypatch.setattr(app_module, "render_template",
                        lambda template, **context: rendered.append(context) or "")
    monkeypatch.setattr(app_module, "flash",
                        lambda message, category="message": flashed.append(message))
    application = app_module.create_app()
    application.config.update(TESTING=True)
    response = form_token.post(application.test_client(),
        f"/config/{name}", data={"action": "check", "text": text})
    assert response.status_code == 200
    (context,) = rendered
    return context["check"], flashed


@pytest.mark.parametrize("name", ["profile", "rules", "settings", "watchlist",
                                  "refused"])
def test_config_check_answers_what_the_web_check_reports(env, monkeypatch, name):
    """The same prediction, compared serialised, and the same refusal. The web
    interface's read-write open comes after the check's own read."""
    text = _candidates(env)[name]
    file = "profile" if name == "refused" else name
    answer = reads.config_check(env.db, env.config, file, text)
    report, flashed = _web_check(env, monkeypatch, file, text)
    if name == "refused":
        assert answer["would_save"] is False and answer["effect"] is None
        assert report is None
        assert flashed == [f"This would not save: {answer['error']}"]
        assert "did you mean locations?" in answer["error"]
    else:
        assert answer["would_save"] is True and answer["error"] is None
        assert _text(answer["effect"]) == _text(report)


def test_config_check_predicts_something_for_profile_and_rules(env):
    """Not vacuous: the candidates move postings, change a setting and match a
    title."""
    candidates = _candidates(env)
    profile = reads.config_check(env.db, env.config, "profile",
                                 candidates["profile"])["effect"]
    # Open postings in Ireland outside Dublin: 3, 4 and 11 in Galway, 5 and 10 in
    # Cork, 12 in "Irlande"; `lost` keeps one example per location.
    assert profile["lost_total"] == 6
    assert sorted(m["location"] for m in profile["lost"]) == [
        "Cork, Ireland", "Galway, Ireland", "Galway, Irlande"]
    # Posting 13, in Toronto, once Canada is acceptable.
    assert profile["gained_total"] == 1
    assert [(m["location"], m["was"], m["now"]) for m in profile["gained"]] == [
        ("Toronto, Canada", "excluded", "acceptable")]
    settings = reads.config_check(env.db, env.config, "settings",
                                  candidates["settings"])["effect"]
    assert settings["changes"] == [{"key": "digest.subject_prefix",
                                    "was": "Vedetta", "now": "Watch"}]
    rules = reads.config_check(env.db, env.config, "rules",
                               candidates["rules"])["effect"]
    assert rules["added"] == ["cluster-quality"]
    assert rules["hits"][0]["n"] == 1


def test_the_contract_records_the_effect_of_each_file(env):
    """Section 6 lists the keys of `effect` for each file; each is the key set
    `config-check` answers for that file."""
    prose = _section_6()
    recorded = {name: sorted(re.findall(r"[a-z_]+", keys)) for name, keys in
                re.findall(r"for `([a-z]+)`, `\{([a-z_, ]+)\}`", prose)}
    assert sorted(recorded) == sorted(reads.CONFIG_NAMES)
    candidates = _candidates(env)
    for name in reads.CONFIG_NAMES:
        effect = reads.config_check(env.db, env.config, name,
                                    candidates[name])["effect"]
        assert sorted(effect) == recorded[name], name


# --- dedupe-report and backfill-report: what --apply would change ---


def test_dedupe_report_is_what_dedupe_apply_changes(env, tmp_path):
    """The pairs reported are exactly the rows `dedupe.apply` changes, on a second
    fixture, and each is closed against `closed_run`."""
    answer = reads.dedupe_report(env.db)
    assert [(p["keep_id"], p["drop_id"]) for p in answer["pairs"]] == [(11, 12)]
    assert answer["closed_run"] == 12
    other = _make_env(tmp_path / "other")
    conn = db_mod.connect(other.db)
    query = "SELECT id, dup_of, closed_run FROM posting ORDER BY id"
    before = {r[0]: (r[1], r[2]) for r in conn.execute(query)}
    dedupe_mod.apply(conn, dedupe_mod.find(conn), answer["closed_run"])
    after = {r[0]: (r[1], r[2]) for r in conn.execute(query)}
    conn.close()
    changed = {pid: after[pid] for pid in after if after[pid] != before[pid]}
    assert changed == {p["drop_id"]: (p["keep_id"], answer["closed_run"])
                       for p in answer["pairs"]}


def test_backfill_report_is_what_backfill_apply_stores(env, tmp_path):
    answer = reads.backfill_report(env.db)
    assert (answer["with_text"], answer["unreadable"]) == (1, 1)
    other = _make_env(tmp_path / "other")
    conn = db_mod.connect(other.db)
    query = "SELECT posting_id FROM posting_text ORDER BY posting_id"
    before = [r[0] for r in conn.execute(query)]
    applied = backfill_mod.backfill(conn, apply=True)
    after = [r[0] for r in conn.execute(query)]
    conn.close()
    assert dataclasses.asdict(applied) == answer
    assert sorted(set(after) - set(before)) == [9]
    assert len(after) - len(before) == answer["with_text"]


# --- arguments refused, and a missing database ---


@pytest.mark.parametrize("verb, args", [
    ("outbox_show", (DB, 0)),
    ("outbox_show", (DB, "3")),
    ("digest_preview", (DB, CFG, None)),
    ("digest_preview", (DB, CFG, True)),
    ("config", (CFG, "secrets")),
    ("config", (CFG, "../settings")),
    ("config", (CFG, None)),
    ("config_check", (DB, CFG, "secrets", "a: 1\n")),
    ("config_check", (DB, CFG, "profile", None)),
    ("config_check", (DB, CFG, "profile", b"locations: {}\n")),
])
def test_an_argument_outside_a_second_half_verb_is_a_bad_request(env, verb, args):
    with pytest.raises(core.ApiError) as raised:
        _call_2(env, verb, args, {})
    assert raised.value.code == "bad_request"


def test_config_example_is_a_flag(env):
    with pytest.raises(core.ApiError) as raised:
        reads.config(env.config, "profile", example="yes")
    assert raised.value.code == "bad_request"


def test_a_missing_database_is_database_missing_for_the_second_half(env, tmp_path):
    missing = tmp_path / "nowhere" / "vedetta.db"
    candidates = _candidates(env)
    for call in [
        lambda: reads.outbox(missing),
        lambda: reads.outbox_show(missing, 3),
        lambda: reads.digest_preview(missing, env.config, 4),
        lambda: reads.config_check(missing, env.config, "profile",
                                   candidates["profile"]),
        lambda: reads.config_check(missing, env.config, "rules", candidates["rules"]),
        lambda: reads.dedupe_report(missing),
        lambda: reads.backfill_report(missing),
        lambda: reads.check(missing),
    ]:
        with pytest.raises(core.ApiError) as raised:
            call()
        assert raised.value.code == "database_missing"
    # What does not depend on the database answers without it (section 6).
    assert reads.config(env.config, "settings")["is_example"] is False
    for name in ("settings", "watchlist"):
        answer = reads.config_check(missing, env.config, name, candidates[name])
        assert answer["would_save"] is True and answer["effect"]["kind"] == name
    assert not (tmp_path / "nowhere").exists()


def test_sources_unwatched_rows_carry_the_report_fields(db):
    (row,) = reads.sources(db)["unwatched"]
    assert set(row) == {"key", "display_name", "careers_url", "open_postings",
                        "last_seen", "last_polled", "gap"}
    assert row["gap"] == "never confirmed" and row["open_postings"] == 0
