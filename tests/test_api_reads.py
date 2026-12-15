"""`vedetta/api/reads.py`: the read verbs `runs`, `run`, `sources`, `source`,
`postings`, `posting` (docs/agent-interface.md, section 6).

The fixture database is built here with the project's own `db.connect` and invented
names only, `.invalid` hosts (ADR-0013). It holds an `error` and a `partial` poll, a
source whose platform has no adapter in this build, an employer no source watches, a
posting whose `raw` is not empty, enough postings to page more than twice, and a run
left `running` with no sign of life for days.

The clock `progress` reads is frozen, so nothing in a golden file depends on when the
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

from vedetta import db as db_mod
from vedetta import facets
from vedetta import progress
from vedetta.api import core, reads
from vedetta.digest import outbox
from vedetta.digest import status as digest_status

# The open-watcher of step 2's tests, reused, not copied.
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
    for run_id, source_id, pid, key in [(4, 3, 3, "job-3"), (11, 3, 3, "job-3"),
                                        (4, 3, 4, "job-4")]:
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
    """No stray golden file that nothing checks, and none missing."""
    assert sorted(os.listdir(GOLDEN)) == sorted(f"{n}.json" for n in CALLS)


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


DOC_ROW = {"posting-text": "posting --text"}


@pytest.mark.parametrize("name", sorted(CALLS))
def test_the_contract_records_the_keys_of_each_golden(name):
    """Section 6's table of keys, against the golden files: the top-level keys of
    `data`, then the keys of each entry for a list or object of objects."""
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
        value = golden[field]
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
_FLAGS = ("workable", "is_remote", "is_hybrid", "is_pipeline", "unseen")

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
