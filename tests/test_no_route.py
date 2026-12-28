"""The no-route rule (ADR-0022, D15): postings of an employer with no route to poll.

The two tables the rule keeps, `no_route_event` and `no_route_notice`, are new tables,
so they need no entry in db.MIGRATIONS: `CREATE ... IF NOT EXISTS` in SCHEMA builds
them on a fresh database and on one that already exists. The schema checks below
prove both.
"""
from __future__ import annotations

import html
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from vedetta import config as config_mod
from vedetta import db
from vedetta import facets
from vedetta import insights
from vedetta import noroute
from vedetta import run as run_mod
from vedetta import runlock
from vedetta.adapters.base import AdapterError, RawPosting
from vedetta.api import reads
from vedetta.digest import rebuild, render

# {table: (columns in order, primary key columns in order)}.
NO_ROUTE_TABLES = {
    "no_route_event": (
        ["id", "run_id", "posting_id", "employer_id", "kind", "why", "anchor_run",
         "run_days"],
        ["id"]),
    "no_route_notice": (
        ["run_id", "employer_id", "anchor_run", "open_count"],
        ["run_id", "employer_id"]),
}

# {index: (table, columns)}.
NO_ROUTE_INDEXES = {
    "no_route_event_posting": ("no_route_event", ["posting_id", "run_id"]),
    "no_route_event_run": ("no_route_event", ["run_id"]),
}

# Every statement the two tables add to SCHEMA, from the first comment line to the
# last index. Matched literally, so a change to the DDL fails here until it is
# changed here too.
NO_ROUTE_DDL_START = "-- Every change the no-route rule makes to posting.closed_run"
NO_ROUTE_DDL_END = "  PRIMARY KEY (run_id, employer_id)\n);\n"


def _table(conn: sqlite3.Connection, name: str) -> tuple[list[str], list[str]] | None:
    """(columns in order, primary key columns in order), or None when there is none."""
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                       (name,)).fetchone()
    if row is None:
        return None
    info = list(conn.execute(f"PRAGMA table_info({name})"))
    pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
    return [r[1] for r in info], pk


def _index(conn: sqlite3.Connection, name: str) -> tuple[str, list[str]] | None:
    """(table, columns) of the index called `name`, or None when there is none."""
    row = conn.execute("SELECT tbl_name FROM sqlite_master WHERE type = 'index' "
                       "AND name = ?", (name,)).fetchone()
    if row is None:
        return None
    return row[0], [r[2] for r in conn.execute(f"PRAGMA index_info({name})")]


def _schema_without_no_route() -> str:
    """The current SCHEMA with the no-route statements taken out: a database created
    before them."""
    schema = db.SCHEMA
    assert schema.count(NO_ROUTE_DDL_START) == 1, "the no-route DDL is not in SCHEMA once"
    assert schema.count(NO_ROUTE_DDL_END) == 1, "the no-route DDL does not end once"
    start = schema.index(NO_ROUTE_DDL_START)
    end = schema.index(NO_ROUTE_DDL_END) + len(NO_ROUTE_DDL_END)
    assert start < end
    old = schema[:start] + schema[end:]
    for name in (*NO_ROUTE_TABLES, *NO_ROUTE_INDEXES):
        assert name not in old, f"{name} is still in the shortened SCHEMA"
    return old


def test_a_fresh_database_has_both_no_route_tables_and_both_indexes(tmp_path):
    conn = db.connect(tmp_path / "fresh.db")
    try:
        for name, shape in NO_ROUTE_TABLES.items():
            assert _table(conn, name) == shape, name
        for name, shape in NO_ROUTE_INDEXES.items():
            assert _index(conn, name) == shape, name
    finally:
        conn.close()


def _snapshot(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")]


def test_an_existing_database_gains_the_no_route_tables_and_keeps_every_row(tmp_path):
    """SCHEMA without the no-route statements stands for a database created before
    them: connect() builds both tables and both indexes, leaves every row as it was,
    and a second connect() changes nothing."""
    path = tmp_path / "existing.db"
    before = sqlite3.connect(str(path))
    try:
        before.executescript(_schema_without_no_route())
        before.executescript("""
            INSERT INTO employer (id, key, display_name, channel)
              VALUES (1, 'emp-1', 'Employer One', 'private');
            INSERT INTO source (id, employer_id, platform, identifier, enabled)
              VALUES (1, 1, 'greenhouse', 'boards.example.invalid', 0);
            INSERT INTO run (id, started_at, trigger, state)
              VALUES (1, '2026-11-01T05:00:00Z', 'schedule', 'finished');
            INSERT INTO posting (id, employer_id, title, title_norm, url,
                                 first_seen_run, last_seen_run)
              VALUES (1, 1, 'Engineer', 'engineer', 'https://jobs.example.invalid/1', 1, 1);
            INSERT INTO triage (posting_id, state, decided_at)
              VALUES (1, 'applied', '2026-11-02T09:30:00Z');
        """)
        before.commit()
        for name in NO_ROUTE_TABLES:
            assert _table(before, name) is None, name
        for name in NO_ROUTE_INDEXES:
            assert _index(before, name) is None, name
        tables = [r[0] for r in before.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        rows = {t: [tuple(r) for r in before.execute(f"SELECT * FROM {t} ORDER BY rowid")]
                for t in tables}
        assert sum(len(r) for r in rows.values()) == 5
    finally:
        before.close()

    conn = db.connect(path)
    try:
        for name, shape in NO_ROUTE_TABLES.items():
            assert _table(conn, name) == shape, name
            assert conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] == 0, name
        for name, shape in NO_ROUTE_INDEXES.items():
            assert _index(conn, name) == shape, name
        for table, kept in rows.items():
            got = [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            assert got == kept, f"{table}: rows lost or altered"
        snapshot = _snapshot(conn)
    finally:
        conn.close()
    again = db.connect(path)
    try:
        assert _snapshot(again) == snapshot
    finally:
        again.close()


# ===================================================================================
# The read functions of vedetta/noroute.py: who qualifies, the wait, the counting.
#
# Runs are inserted with explicit dates, states and triggers, and notices are inserted
# as the end step of each scheduled run would write them, so every count below is
# decided by the rows in the test and by nothing else.

DAY0 = date(2026, 9, 1)


def _day(n: int) -> str:
    """The UTC date `n` days after DAY0, as YYYY-MM-DD."""
    return (DAY0 + timedelta(days=n)).isoformat()


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "noroute.db")
    yield connection
    connection.close()


def _employer(conn, key: str, enabled: int = 1) -> int:
    cur = conn.execute(
        "INSERT INTO employer (key, display_name, enabled) VALUES (?,?,?)",
        (key, f"Employer {key}", enabled))
    conn.commit()
    return cur.lastrowid


def _source(conn, employer_id: int, enabled: int = 1, verified: bool = True,
            health: str = "unknown", identifier: str | None = None) -> int:
    cur = conn.execute(
        """INSERT INTO source (employer_id, platform, identifier, verified_on, enabled,
                               health) VALUES (?,?,?,?,?,?)""",
        (employer_id, "greenhouse",
         identifier or f"board-{employer_id}-{enabled}-{int(verified)}.example.invalid",
         "2026-08-01" if verified else None, enabled, health))
    conn.commit()
    return cur.lastrowid


def _run(conn, day: int, hour: int = 5, trigger: str = "schedule",
         state: str = "finished") -> int:
    cur = conn.execute(
        "INSERT INTO run (started_at, trigger, state) VALUES (?,?,?)",
        (f"{_day(day)}T{hour:02d}:00:00+00:00", trigger, state))
    conn.commit()
    return cur.lastrowid


def _finish(conn, run_id: int) -> None:
    conn.execute("UPDATE run SET state = 'finished' WHERE id = ?", (run_id,))
    conn.commit()


def _poll(conn, run_id: int, source_id: int, outcome: str = "ok") -> None:
    conn.execute("INSERT INTO source_poll (run_id, source_id, outcome) VALUES (?,?,?)",
                 (run_id, source_id, outcome))
    conn.commit()


def _posting(conn, employer_id: int, seen_run: int, closed_run: int | None = None,
             title: str = "Engineer") -> int:
    cur = conn.execute(
        """INSERT INTO posting (employer_id, title, title_norm, url, first_seen_run,
                                last_seen_run, closed_run) VALUES (?,?,?,?,?,?,?)""",
        (employer_id, title, title.lower(), "https://jobs.example.invalid/x",
         seen_run, seen_run, closed_run))
    conn.commit()
    return cur.lastrowid


def _notice(conn, run_id: int, employer_id: int, anchor_run: int | None,
            open_count: int = 1) -> None:
    conn.execute(
        """INSERT INTO no_route_notice (run_id, employer_id, anchor_run, open_count)
           VALUES (?,?,?,?)""", (run_id, employer_id, anchor_run, open_count))
    conn.commit()


def _pending(answer: dict, employer_id: int) -> dict | None:
    rows = [r for r in answer["pending"] if r["employer_id"] == employer_id]
    assert len(rows) <= 1
    return rows[0] if rows else None


def _switched_off_employer(conn, key: str = "a", postings: int = 2):
    """The D15 shape after a switch-off: one verified source, polled `ok` in run 1 on
    DAY0, then disabled. Returns (employer_id, source_id, anchor run)."""
    employer = _employer(conn, key)
    source = _source(conn, employer)
    first = _run(conn, 0)
    _poll(conn, first, source)
    for n in range(postings):
        _posting(conn, employer, first, title=f"Engineer {n}")
    conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (source,))
    conn.commit()
    return employer, source, first


def _noticed_dates(conn, employer_id: int, anchor: int, days) -> list[int]:
    """One finished scheduled run per date in `days`, each with the employer's notice."""
    runs = []
    for day in days:
        run_id = _run(conn, day)
        _notice(conn, run_id, employer_id, anchor)
        runs.append(run_id)
    return runs


def test_t8_the_constants_are_28_and_750():
    assert noroute.WAIT_DAYS == 28
    assert noroute.LIMIT == 750


def test_t2_exactly_28_noticed_dates_is_due_27_is_not(conn):
    employer, _source_id, anchor = _switched_off_employer(conn)
    _noticed_dates(conn, employer, anchor, range(1, 28))          # 27 dates

    row = _pending(noroute.status(conn), employer)
    assert row is not None, "the employer is not listed at all"
    assert (row["days"], row["due"]) == (27, False)
    following = _run(conn, 28, state="running")
    row = _pending(noroute.status(conn, run_id=following), employer)
    assert (row["days"], row["due"]) == (27, False)

    _notice(conn, following, employer, anchor)                    # the 28th date
    _finish(conn, following)
    row = _pending(noroute.status(conn), employer)
    assert (row["days"], row["due"]) == (28, True)
    after = _run(conn, 29, state="running")
    answer = noroute.status(conn, run_id=after)
    row = _pending(answer, employer)
    assert (row["days"], row["due"]) == (28, True)
    assert answer["due_total"] == 2 and answer["without_route"] == 2


def test_t3_a_failed_run_does_not_count(conn):
    employer, _source_id, anchor = _switched_off_employer(conn)
    _noticed_dates(conn, employer, anchor, range(1, 28))          # 27 finished dates
    failed = _run(conn, 28, state="failed")
    _notice(conn, failed, employer, anchor)                       # a 28th, in a failed run

    row = _pending(noroute.status(conn), employer)
    assert (row["days"], row["due"]) == (27, False)
    row = _pending(noroute.status(conn, run_id=_run(conn, 29, state="running")),
                   employer)
    assert (row["days"], row["due"]) == (27, False)


def test_t3_a_manual_run_does_not_count(conn):
    """Only scheduled runs count: 27 dates noticed by finished scheduled runs, and a
    28th date whose only notice belongs to a finished manual run, is not due."""
    employer, _source_id, anchor = _switched_off_employer(conn)
    _noticed_dates(conn, employer, anchor, range(1, 28))          # 27 scheduled dates
    manual = _run(conn, 28, trigger="manual")
    _notice(conn, manual, employer, anchor)                       # a 28th, in a manual run

    row = _pending(noroute.status(conn), employer)
    assert (row["days"], row["due"]) == (27, False)
    row = _pending(noroute.status(conn, run_id=_run(conn, 29, state="running")),
                   employer)
    assert (row["days"], row["due"]) == (27, False)


def test_t3_the_anchor_runs_own_notice_does_not_count(conn):
    """The count starts after the anchor: a notice written by the anchor run itself,
    on a date no later run repeats, adds nothing. With 27 later noticed dates the
    employer is not due."""
    employer, _source_id, anchor = _switched_off_employer(conn)
    _notice(conn, anchor, employer, anchor)                       # the anchor's own, DAY0
    _noticed_dates(conn, employer, anchor, range(1, 28))          # 27 later dates

    row = _pending(noroute.status(conn), employer)
    assert row["anchor_run"] == anchor
    assert (row["days"], row["due"]) == (27, False)
    row = _pending(noroute.status(conn, run_id=_run(conn, 28, state="running")),
                   employer)
    assert (row["days"], row["due"], row["anchor_run"]) == (27, False, anchor)


def _three_runs_on_one_date(conn, employer, anchor, day):
    """Three scheduled runs on one date, each counted before it is finished and then
    finished with its notice, as the end step writes it. Returns the three counts."""
    counts = []
    for hour in (5, 11, 17):
        run_id = _run(conn, day, hour=hour, state="running")
        counts.append(_pending(noroute.status(conn, run_id=run_id), employer)["days"])
        _notice(conn, run_id, employer, anchor)
        _finish(conn, run_id)
    return counts


def test_t3_two_scheduled_runs_on_one_date_count_once(conn):
    """With 3 earlier noticed dates, three scheduled runs on one new date count 3, 4
    and 4: a run never sees its own notice, and a date adds at most 1."""
    employer, _source_id, anchor = _switched_off_employer(conn)
    _noticed_dates(conn, employer, anchor, range(1, 4))

    assert _three_runs_on_one_date(conn, employer, anchor, 4) == [3, 4, 4]
    assert _pending(noroute.status(conn), employer)["days"] == 4


def test_t3_the_second_run_on_the_28th_date_is_due(conn):
    """With 27 earlier noticed dates, the first run on the 28th date counts 27 and is
    not due; the second counts 28 and is."""
    employer, _source_id, anchor = _switched_off_employer(conn)
    _noticed_dates(conn, employer, anchor, range(1, 28))

    first = _run(conn, 28, hour=5, state="running")
    row = _pending(noroute.status(conn, run_id=first), employer)
    assert (row["days"], row["due"]) == (27, False)
    _notice(conn, first, employer, anchor)
    _finish(conn, first)

    second = _run(conn, 28, hour=11, state="running")
    row = _pending(noroute.status(conn, run_id=second), employer)
    assert (row["days"], row["due"]) == (28, True)


def test_t4_the_count_starts_at_the_last_poll_not_at_the_last_sighting(conn):
    """A source erroring for 40 runs and switched off on the date of the last of them
    is not due: the count starts at that last poll.

    Before those 40 runs, 30 notice rows of finished scheduled runs list the
    employer on 30 dates (inserted directly, the source still enabled: only the
    rows matter here). Its postings were last seen in run 1, before all of them, so
    a count anchored on the last sighting would find those 30 dates and make the
    employer due; anchored on the last poll it finds none."""
    employer = _employer(conn, "a")
    source = _source(conn, employer)
    first = _run(conn, 0)
    _poll(conn, first, source)
    _posting(conn, employer, first, title="Engineer 0")
    _posting(conn, employer, first, title="Engineer 1")
    noticed = _noticed_dates(conn, employer, first, range(1, 31))   # 30 earlier dates
    assert len(noticed) >= noroute.WAIT_DAYS

    last = None
    for day in range(31, 71):                                       # 40 erroring runs
        last = _run(conn, day)
        _poll(conn, last, source, outcome="error")
    conn.execute("UPDATE source SET enabled = 0, health = 'error' WHERE id = ?",
                 (source,))
    conn.commit()

    row = _pending(noroute.status(conn), employer)
    assert row is not None, "the employer is not listed at all"
    assert (row["days"], row["due"]) == (0, False)
    assert row["anchor_run"] == last
    row = _pending(noroute.status(conn, run_id=_run(conn, 71, state="running")),
                   employer)
    assert (row["days"], row["due"], row["anchor_run"]) == (0, False, last)


@pytest.mark.parametrize("case", ["erroring", "silent", "partial", "no-poll-this-run"])
def test_t5_an_enabled_verified_source_keeps_the_employer_out(conn, case):
    """However badly an enabled, verified route is doing, its employer is not off
    route: it is polled, and it is not this rule's case (ADR-0022)."""
    employer = _employer(conn, "a")
    first = _run(conn, 0)
    source = _source(conn, employer, health="ok")
    _poll(conn, first, source)
    _posting(conn, employer, first)
    outcome = {"erroring": "error", "silent": "empty", "partial": "partial",
               "no-poll-this-run": None}[case]
    for day in range(1, 41):
        run_id = _run(conn, day)
        _notice(conn, run_id, employer, first)   # even listed by mistake, it stays out
        if outcome is not None:
            _poll(conn, run_id, source, outcome=outcome)
    if outcome is not None:
        conn.execute("UPDATE source SET health = ? WHERE id = ?", (outcome, source))
        conn.commit()

    assert employer not in [r["employer_id"] for r in noroute.off_route(conn)]
    answer = noroute.status(conn, run_id=_run(conn, 41, state="running"))
    assert _pending(answer, employer) is None
    assert answer["due_total"] == 0 and answer["without_route"] == 0


def test_t6_who_qualifies_and_who_does_not(conn):
    """The D15 shape qualifies: a verified source switched off, beside an enabled
    source nobody confirmed. A disabled employer never does, with or without an
    enabled, verified source."""
    first = _run(conn, 0)
    d15 = _employer(conn, "d15")
    _source(conn, d15, enabled=0, verified=True)
    _source(conn, d15, enabled=1, verified=False)
    _posting(conn, d15, first)
    off_alone = _employer(conn, "off-alone", enabled=0)
    _posting(conn, off_alone, first)
    off_routed = _employer(conn, "off-routed", enabled=0)
    _source(conn, off_routed, enabled=1, verified=True)
    _posting(conn, off_routed, first)

    assert [r["employer_id"] for r in noroute.off_route(conn)] == [d15]
    assert [r["employer_id"] for r in noroute.status(conn)["pending"]] == [d15]


def test_t6_a_source_removed_from_the_watchlist_file_stays_out_after_a_sync(conn):
    """Sync is upsert-only: a source taken out of the file stays enabled and verified
    in the database, so its employer is still polled and not off route."""
    entry = {"key": "kept", "display_name": "Employer kept",
             "sources": [{"platform": "greenhouse", "identifier": "kept.example.invalid",
                          "verified_on": "2026-08-01"}]}
    config_mod.sync_watchlist(conn, {"employers": [entry]})
    employer = conn.execute("SELECT id FROM employer WHERE key = 'kept'").fetchone()[0]
    _posting(conn, employer, _run(conn, 0))

    config_mod.sync_watchlist(conn, {"employers": [{**entry, "sources": []}]})
    assert [tuple(r) for r in conn.execute(
        "SELECT enabled, verified_on IS NOT NULL FROM source WHERE employer_id = ?",
        (employer,))] == [(1, 1)]
    assert noroute.off_route(conn) == []
    assert noroute.status(conn)["pending"] == []


def test_t7_off_route_is_exactly_the_unwatched_set_and_never_the_polled_one(conn):
    """Over the eight combinations of employer enabled, source enabled and source
    verified, one employer each with one source."""
    for e_on in (0, 1):
        for s_on in (0, 1):
            for verified in (False, True):
                key = f"e{e_on}-s{s_on}-v{int(verified)}"
                _source(conn, _employer(conn, key, enabled=e_on), enabled=s_on,
                        verified=verified)

    off = {r["key"] for r in noroute.off_route(conn)}
    assert off == {r["key"] for r in run_mod.unwatched(conn)}
    assert off == {"e1-s0-v0", "e1-s0-v1", "e1-s1-v0"}
    assert not off & {s["employer_key"] for s in run_mod.verified_sources(conn)}
    assert [sorted(r) for r in noroute.off_route(conn)] == \
        [["display_name", "employer_id", "key"]] * 3


def test_t20_no_notice_means_not_due_however_old_the_last_poll(conn):
    """The first run on the new code: the last poll is 40 dates old and no notice
    exists, so nothing is due. Runs are not notices."""
    employer, _source_id, _anchor = _switched_off_employer(conn)
    for day in range(1, 41):
        _run(conn, day)

    row = _pending(noroute.status(conn), employer)
    assert (row["days"], row["due"]) == (0, False)
    row = _pending(noroute.status(conn, run_id=_run(conn, 41, state="running")),
                   employer)
    assert (row["days"], row["due"]) == (0, False)


def test_status_answers_the_keys_of_its_shape(conn):
    """`status`, its pending rows and its batch rows carry exactly the recorded keys;
    `last_seen` and `last_polled` are the dates `run.unwatched` gives."""
    employer, source, anchor = _switched_off_employer(conn, postings=3)
    later = _run(conn, 5)
    seen = _posting(conn, employer, later, title="Engineer later")
    ended = _run(conn, 6)
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (ended, seen))
    conn.execute(
        """INSERT INTO no_route_event (run_id, posting_id, employer_id, kind, why,
                                       anchor_run, run_days)
           VALUES (?,?,?,'ended','no enabled and verified source',?,28)""",
        (ended, seen, employer, anchor))
    conn.commit()

    answer = noroute.status(conn)
    assert set(answer) == {"pending", "batches", "due_total", "without_route",
                           "wait_days", "limit"}
    assert (answer["wait_days"], answer["limit"]) == (28, 750)
    row = _pending(answer, employer)
    assert tuple(row) == noroute.PENDING_KEYS
    unwatched = [r for r in run_mod.unwatched(conn) if r["key"] == "a"][0]
    assert (row["last_seen"], row["last_polled"]) == \
        (unwatched["last_seen"], unwatched["last_polled"]) == (_day(0), _day(0))
    assert (row["open_count"], row["anchor_run"]) == (3, anchor)
    assert [tuple(b) for b in answer["batches"]] == [noroute.BATCH_KEYS]
    assert answer["batches"][0]["run_id"] == ended
    assert (answer["batches"][0]["ended"], answer["batches"][0]["still_ended"]) == (1, 1)
    assert noroute.status(conn, run_id=_run(conn, 7, state="running"))["batches"] == []


def test_status_totals_due_and_without_route_apart(conn):
    """`due_total` counts the open postings of the due employers only; `without_route`
    counts those of every listed employer, due or not."""
    due, _s1, due_anchor = _switched_off_employer(conn, key="due", postings=2)
    waiting, _s2, _a2 = _switched_off_employer(conn, key="waiting", postings=3)
    _noticed_dates(conn, due, due_anchor, range(1, 29))           # 28 dates: due

    for answer in (noroute.status(conn),
                   noroute.status(conn, run_id=_run(conn, 29, state="running"))):
        assert (_pending(answer, due)["due"], _pending(answer, waiting)["due"]) == \
            (True, False)
        assert (_pending(answer, due)["open_count"],
                _pending(answer, waiting)["open_count"]) == (2, 3)
        assert (answer["due_total"], answer["without_route"]) == (2, 5)


def test_the_key_constants():
    assert noroute.REPORT_KEYS == (
        "state", "ended", "restored", "pending", "held_total", "without_route",
        "limit", "wait_days", "failed_step", "error")
    assert noroute.ENDED_KEYS == (
        "employer_id", "display_name", "count", "last_seen", "last_polled", "why",
        "triaged")
    assert noroute.RESTORED_KEYS == (
        "employer_id", "display_name", "restored", "why", "posting_ids")
    assert noroute.REPORT_PENDING_KEYS == (
        "employer_id", "display_name", "open_count", "last_polled", "d", "due")


def test_ended_clause_holds_only_for_the_run_that_ended_the_row(conn):
    employer, _source_id, anchor = _switched_off_employer(conn, postings=0)
    ended_run = _run(conn, 3)
    later_run = _run(conn, 4)
    still = _posting(conn, employer, anchor, closed_run=ended_run, title="Still ended")
    closed = _posting(conn, employer, anchor, closed_run=later_run, title="Closed later")
    open_ = _posting(conn, employer, anchor, title="Open")
    for posting in (still, closed):
        conn.execute(
            """INSERT INTO no_route_event (run_id, posting_id, employer_id, kind, why)
               VALUES (?,?,?,'ended','no enabled and verified source')""",
            (ended_run, posting, employer))
    conn.commit()
    clause = noroute.ended_clause(conn, "p")
    held = [r[0] for r in conn.execute(
        f"SELECT p.id FROM posting p WHERE {clause} ORDER BY p.id")]
    assert held == [still]
    assert open_ not in held


def test_without_the_tables_the_readers_answer_empty(tmp_path):
    """A database that never had a writing open since the deployment, read as the
    read-only API reads it."""
    path = tmp_path / "old.db"
    old = sqlite3.connect(str(path))
    old.executescript(_schema_without_no_route())
    old.executescript("""
        INSERT INTO employer (id, key, display_name) VALUES (1, 'a', 'Employer a');
        INSERT INTO run (id, started_at, trigger, state)
          VALUES (1, '2026-09-01T05:00:00+00:00', 'schedule', 'finished');
        INSERT INTO posting (id, employer_id, title, title_norm, first_seen_run,
                             last_seen_run) VALUES (1, 1, 'Engineer', 'engineer', 1, 1);
    """)
    old.commit()
    old.close()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    try:
        assert noroute.ended_clause(conn, "p") == "0"
        answer = noroute.status(conn)
        assert (answer["pending"], answer["batches"], answer["due_total"],
                answer["without_route"]) == ([], [], 0, 0)
        assert conn.execute(
            f"SELECT count(*) FROM posting p WHERE {noroute.ended_clause(conn, 'p')}"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_switched_on_reads_no_route_enabled_and_defaults_to_true(tmp_path):
    def cfg(settings):
        return config_mod.Config(root=tmp_path, settings=settings)
    assert noroute.switched_on(cfg({})) is True
    assert noroute.switched_on(cfg({"no_route": None})) is True
    assert noroute.switched_on(cfg({"no_route": {}})) is True
    assert noroute.switched_on(cfg({"no_route": {"enabled": True}})) is True
    assert noroute.switched_on(cfg({"no_route": {"enabled": False}})) is False


NOT_A_SWITCH = "'no_route' must be a mapping, or true or false"
NOT_A_BOOLEAN_ENABLED = "'no_route.enabled' must be true or false"


@pytest.mark.parametrize("settings, expected", [
    ({}, True),
    ({"no_route": None}, True),
    ({"no_route": True}, True),
    ({"no_route": False}, False),
    ({"no_route": {}}, True),
    ({"no_route": {"enabled": True}}, True),
    ({"no_route": {"enabled": False}}, False),
], ids=["absent", "null", "bare-true", "bare-false", "empty-mapping", "enabled-true",
        "enabled-false"])
def test_switched_on_reads_a_bare_boolean_or_the_mapping(tmp_path, settings, expected):
    """ADR-0022: a bare `no_route: false` is the switch; absent or null is on."""
    cfg = config_mod.Config(root=tmp_path, settings=settings)
    assert noroute.switched_on(cfg) is expected


@pytest.mark.parametrize("value", [None, "false", "true", 0, 1, [], {}],
                         ids=["null", "string-false", "string-true", "zero", "one",
                              "list", "mapping"])
def test_switched_on_refuses_an_enabled_that_is_not_a_boolean(tmp_path, value):
    cfg = config_mod.Config(root=tmp_path, settings={"no_route": {"enabled": value}})
    with pytest.raises(ValueError) as caught:
        noroute.switched_on(cfg)
    assert str(caught.value) == NOT_A_BOOLEAN_ENABLED


@pytest.mark.parametrize("value", ["off", "false", "", 0, 1, 7, [], [False], 0.0],
                         ids=["off", "string-false", "empty-string", "zero", "one",
                              "seven", "empty-list", "list", "float"])
def test_switched_on_refuses_a_value_that_is_neither_a_mapping_nor_a_boolean(
        tmp_path, value):
    """0 and 1 are not booleans here, and an empty string or list is not "absent"."""
    cfg = config_mod.Config(root=tmp_path, settings={"no_route": value})
    with pytest.raises(ValueError) as caught:
        noroute.switched_on(cfg)
    assert str(caught.value) == NOT_A_SWITCH


# ===================================================================================
# Conditions of the read functions that the tests above do not decide on their own:
# whose poll anchors the wait, the fallback anchor, the run's own and later notices,
# which events make a posting "ended by this rule", the ending batches, and the dates
# and order of the pending rows.


def _event(conn, run_id: int, posting_id: int, employer_id: int,
           kind: str = "ended") -> None:
    why = {"ended": "no enabled and verified source", "restored": "route back"}[kind]
    conn.execute(
        """INSERT INTO no_route_event (run_id, posting_id, employer_id, kind, why)
           VALUES (?,?,?,?,?)""", (run_id, posting_id, employer_id, kind, why))
    conn.commit()


def _held(conn) -> list[int]:
    """The ids of the postings `ended_clause` holds ended, in id order."""
    clause = noroute.ended_clause(conn, "p")
    return [r[0] for r in conn.execute(
        f"SELECT p.id FROM posting p WHERE {clause} ORDER BY p.id")]


def test_the_anchor_is_this_employers_last_poll_not_any_sources(conn):
    """Another employer's source is polled in every run up to the latest; the
    qualifying employer was last polled on DAY0 and has 28 noticed dates since. Its
    wait starts at its own last poll, so it is due."""
    employer, _source_id, anchor = _switched_off_employer(conn)
    other = _employer(conn, "polled")
    other_source = _source(conn, other)
    _poll(conn, anchor, other_source)
    for run_id in _noticed_dates(conn, employer, anchor, range(1, 29)):   # 28 dates
        _poll(conn, run_id, other_source)

    row = _pending(noroute.status(conn), employer)
    assert (row["anchor_run"], row["days"], row["due"]) == (anchor, 28, True)
    following = _run(conn, 29, state="running")
    _poll(conn, following, other_source)
    row = _pending(noroute.status(conn, run_id=following), employer)
    assert (row["anchor_run"], row["days"], row["due"]) == (anchor, 28, True)


def test_a_never_polled_employer_is_anchored_at_the_last_run_that_saw_its_postings(conn):
    """No source_poll row exists for the employer. Its open postings were last seen in
    two runs, and another employer's posting was seen in a still later run. The wait
    starts at the later of its own two sightings: 28 dates, against 31 from the earlier
    sighting and 2 from the other employer's."""
    employer = _employer(conn, "never-polled")
    other = _employer(conn, "other", enabled=0)
    early = _run(conn, 0)
    _posting(conn, employer, early, title="Engineer early")
    _noticed_dates(conn, employer, None, range(1, 4))                # 3 dates
    late = _run(conn, 4)
    _posting(conn, employer, late, title="Engineer late")
    _noticed_dates(conn, employer, late, range(5, 31))               # 26 dates
    elsewhere = _run(conn, 31)
    _posting(conn, other, elsewhere, title="Engineer elsewhere")
    _noticed_dates(conn, employer, late, range(32, 34))              # 2 dates
    assert conn.execute("SELECT count(*) FROM source_poll").fetchone()[0] == 0

    row = _pending(noroute.status(conn), employer)
    assert (row["anchor_run"], row["days"], row["due"]) == (late, 28, True)
    row = _pending(noroute.status(conn, run_id=_run(conn, 34, state="running")),
                   employer)
    assert (row["anchor_run"], row["days"], row["due"]) == (late, 28, True)


def test_a_given_run_counts_neither_its_own_notice_nor_a_later_runs(conn):
    """27 earlier noticed dates, then run X on a 28th date holding its own notice, then
    a later run on a 29th date holding one. Counted for X: 27, not due. Counted between
    runs: 29, due."""
    employer, _source_id, anchor = _switched_off_employer(conn)
    _noticed_dates(conn, employer, anchor, range(1, 28))             # 27 dates
    x, _later = _noticed_dates(conn, employer, anchor, [28, 29])

    row = _pending(noroute.status(conn, run_id=x), employer)
    assert (row["days"], row["due"]) == (27, False)
    row = _pending(noroute.status(conn), employer)
    assert (row["days"], row["due"]) == (29, True)


def test_ended_clause_is_about_that_posting(conn):
    """In one run the rule ends one posting, and the ordinary rule closes another
    employer's posting. Only the first is held ended."""
    employer, _source_id, anchor = _switched_off_employer(conn, postings=0)
    other = _employer(conn, "ordinary")
    one_run = _run(conn, 3)
    ended = _posting(conn, employer, anchor, closed_run=one_run, title="Ended")
    closed = _posting(conn, other, anchor, closed_run=one_run, title="Closed")
    _event(conn, one_run, ended, employer)

    assert _held(conn) == [ended]
    assert closed not in _held(conn)


def test_ended_clause_needs_an_ended_event_not_any_event(conn):
    """A route comes back: the posting ended in one run is restored in run R, and R's
    poll no longer lists it, so the ordinary rule closes it in R. R wrote a `restored`
    event for it, not an `ended` one: it is not held ended. A posting still ended
    beside it is."""
    employer, _source_id, anchor = _switched_off_employer(conn, postings=0)
    ended_run = _run(conn, 3)
    back = _run(conn, 4)
    returned = _posting(conn, employer, anchor, closed_run=back, title="Returned")
    still = _posting(conn, employer, anchor, closed_run=ended_run, title="Still ended")
    _event(conn, ended_run, returned, employer)
    _event(conn, ended_run, still, employer)
    _event(conn, back, returned, employer, kind="restored")

    assert _held(conn) == [still]


def test_status_batches_one_row_per_run_and_employer_newest_first(conn):
    """Two runs end postings of two employers. Since then one posting was restored
    (open again) and one restored and closed again by the ordinary rule: each batch
    keeps its `ended` count and its `still_ended` falls."""
    a, _sa, anchor_a = _switched_off_employer(conn, key="a", postings=0)
    b, _sb, anchor_b = _switched_off_employer(conn, key="b", postings=0)
    first = _run(conn, 30)
    second = _run(conn, 31)
    restored_run = _run(conn, 32)
    ordinary = _run(conn, 33)
    a1 = _posting(conn, a, anchor_a, closed_run=first, title="a1")
    a2 = _posting(conn, a, anchor_a, title="a2")                  # restored: open
    b1 = _posting(conn, b, anchor_b, closed_run=ordinary, title="b1")  # closed again
    b2 = _posting(conn, b, anchor_b, closed_run=second, title="b2")
    b3 = _posting(conn, b, anchor_b, closed_run=second, title="b3")
    for posting, employer in ((a1, a), (a2, a), (b1, b)):
        _event(conn, first, posting, employer)
    for posting in (b2, b3):
        _event(conn, second, posting, b)
    _event(conn, restored_run, a2, a, kind="restored")
    _event(conn, restored_run, b1, b, kind="restored")

    assert noroute.status(conn)["batches"] == [
        {"run_id": second, "employer_id": b, "display_name": "Employer b",
         "ended": 2, "still_ended": 2},
        {"run_id": first, "employer_id": a, "display_name": "Employer a",
         "ended": 2, "still_ended": 1},
        {"run_id": first, "employer_id": b, "display_name": "Employer b",
         "ended": 1, "still_ended": 0},
    ]


def test_status_batches_count_as_still_ended_only_what_that_batch_holds(conn):
    """One scheduled run ends both postings of an employer. Its route comes back: the
    next run restores both, polls, and the ordinary rule closes one of them. The route
    goes again, and after 28 new noticed dates a later run ends the other one again.
    The first batch holds nothing any more (2 ended, 0 still ended), although one of
    its postings is ended by the rule again; the later batch holds that one."""
    employer, source, anchor = _switched_off_employer(conn, postings=2)
    first_posting, second_posting = _postings_of(conn, employer)
    _noticed_dates(conn, employer, anchor, range(1, 29))           # 28 dates
    first = _run(conn, 29, state="running")
    assert [r["count"] for r in _close(conn, first)["ended"]] == [2]
    _finish(conn, first)
    conn.execute("UPDATE source SET enabled = 1 WHERE id = ?", (source,))
    conn.commit()
    back = _run(conn, 30, state="running")
    assert [r["posting_ids"] for r in noroute.restore(conn, back, everything=False)] \
        == [[first_posting, second_posting]]
    _poll(conn, back, source)
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (back, second_posting))
    conn.commit()
    _finish(conn, back)
    conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (source,))
    conn.commit()
    _noticed_dates(conn, employer, back, range(31, 59))            # 28 new dates
    again = _run(conn, 59, state="running")
    assert [r["count"] for r in _close(conn, again)["ended"]] == [1]
    _finish(conn, again)
    assert _closed_runs(conn, [first_posting, second_posting]) == {
        first_posting: again, second_posting: back}

    assert [(b["run_id"], b["ended"], b["still_ended"])
            for b in noroute.status(conn)["batches"]] == [(again, 1, 1), (first, 2, 0)]


def test_pending_dates_and_order_are_those_of_unwatched(conn):
    """Two qualifying employers, inserted in the reverse of their name order, each
    polled on several dates and holding open postings last seen in different runs, and
    a third employer, still polled, with later dates. Each pending row carries its own
    employer's newest sighting and newest poll, as `run.unwatched` does, and the rows
    of `pending` and of `off_route` come in name order."""
    b = _employer(conn, "b")
    a = _employer(conn, "a")
    source_b = _source(conn, b)
    source_a = _source(conn, a)
    polled = _employer(conn, "c")
    source_c = _source(conn, polled)

    r0 = _run(conn, 0)
    _poll(conn, r0, source_a)
    _poll(conn, r0, source_b)
    _posting(conn, a, r0, title="a seen first")
    _posting(conn, b, r0, title="b seen first")
    r1 = _run(conn, 2)
    _poll(conn, r1, source_a)
    _poll(conn, r1, source_b)
    _posting(conn, a, r1, title="a seen last")
    _poll(conn, _run(conn, 4), source_a)
    r3 = _run(conn, 6)
    _poll(conn, r3, source_b)
    _posting(conn, b, r3, title="b seen last")
    _poll(conn, _run(conn, 8), source_b)
    r5 = _run(conn, 10)
    _poll(conn, r5, source_c)
    _posting(conn, polled, r5, title="c seen")
    conn.execute("UPDATE source SET enabled = 0 WHERE id IN (?, ?)", (source_a, source_b))
    conn.commit()

    unwatched = {r["key"]: r for r in run_mod.unwatched(conn)}
    assert set(unwatched) == {"a", "b"}
    answer = noroute.status(conn)
    assert [r["employer_id"] for r in answer["pending"]] == [a, b]
    assert [r["employer_id"] for r in noroute.off_route(conn)] == [a, b]
    expected = {"a": (_day(2), _day(4)), "b": (_day(6), _day(8))}
    for row in answer["pending"]:
        dates = (row["last_seen"], row["last_polled"])
        assert dates == expected[row["key"]], row["key"]
        assert dates == (unwatched[row["key"]]["last_seen"],
                         unwatched[row["key"]]["last_polled"]), row["key"]


# ===================================================================================
# The restore step, noroute.restore: before the polls of every run, reopen the postings
# the rule still holds, for the employers back in the polling selection (switch on) or
# for all of them (switch off).


def _ended_by_rule(conn, employer_id: int, seen_run: int, ended_run: int,
                   title: str) -> int:
    """A posting the rule ended in `ended_run`: closed there, with its `ended` event."""
    posting = _posting(conn, employer_id, seen_run, closed_run=ended_run, title=title)
    _event(conn, ended_run, posting, employer_id)
    return posting


def _closed_runs(conn, posting_ids) -> dict:
    return {posting: conn.execute("SELECT closed_run FROM posting WHERE id = ?",
                                  (posting,)).fetchone()[0]
            for posting in posting_ids}


def _restored_events(conn) -> list[tuple]:
    """Every `restored` event, as (run_id, posting_id, employer_id, why, anchor_run,
    run_days), in posting order."""
    return [tuple(r) for r in conn.execute(
        """SELECT run_id, posting_id, employer_id, why, anchor_run, run_days
           FROM no_route_event WHERE kind = 'restored' ORDER BY posting_id, id""")]


def _other_postings(conn, seen_run: int, count: int = 10) -> None:
    """Postings of a disabled employer nobody restores, so that the ids of postings
    and of employers made after them never coincide."""
    filler = _employer(conn, "filler", enabled=0)
    for n in range(count):
        _posting(conn, filler, seen_run, title=f"Other {n}")


def _employer_with(conn, key: str, employer_enabled: int = 1, source_enabled: int = 1,
                   verified: bool = True) -> int:
    """An employer with one source of the given state."""
    employer = _employer(conn, key, enabled=employer_enabled)
    _source(conn, employer, enabled=source_enabled, verified=verified)
    return employer


def test_t24_restore_with_the_switch_on_reopens_only_the_polling_selection(conn):
    """The rule ended one posting of each of five employers. Since then one employer has
    an enabled, verified source again; the others are each short of one condition of
    the polling selection (employer disabled, source disabled, source never confirmed),
    or still have no source at all. Only the first gets its posting back."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    _other_postings(conn, seen)
    back = _employer_with(conn, "back")
    employer_off = _employer_with(conn, "employer-off", employer_enabled=0)
    source_off = _employer_with(conn, "source-off", source_enabled=0)
    unverified = _employer_with(conn, "unverified", verified=False)
    no_source = _employer(conn, "no-source")
    postings = {employer: _ended_by_rule(conn, employer, seen, ended_run, f"Ended {employer}")
                for employer in (back, employer_off, source_off, unverified, no_source)}
    this_run = _run(conn, 31, state="running")

    answer = noroute.restore(conn, this_run, everything=False)

    assert answer == [{"employer_id": back, "display_name": "Employer back", "restored": 1,
                       "why": "route back", "posting_ids": [postings[back]]}]
    closed = _closed_runs(conn, postings.values())
    assert closed == {posting: None if employer == back else ended_run
                      for employer, posting in postings.items()}
    assert _restored_events(conn) == [(this_run, postings[back], back, "route back",
                                       None, None)]
    assert _held(conn) == sorted(p for e, p in postings.items() if e != back)


def test_t24_restore_reopens_only_rows_the_rule_still_holds(conn):
    """The employer is back in the polling selection. Of its closed postings only the
    one the rule still holds is reopened: not one the rule ended and the ordinary rule
    closed again in a later run, not one the ordinary rule closed in the very run in
    which the rule ended another, and not one closed by the ordinary rule alone. An
    open posting gets no event. Its first and last sightings are kept."""
    employer = _employer_with(conn, "back")
    seen = _run(conn, 0)
    later_seen = _run(conn, 1)
    ended_run = _run(conn, 30)
    ordinary = _run(conn, 31)
    held = _ended_by_rule(conn, employer, seen, ended_run, "Held")
    conn.execute("UPDATE posting SET last_seen_run = ? WHERE id = ?", (later_seen, held))
    conn.commit()
    closed_again = _ended_by_rule(conn, employer, seen, ended_run, "Closed again")
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (ordinary, closed_again))
    conn.commit()
    same_run = _posting(conn, employer, seen, closed_run=ended_run, title="Same run")
    plain = _posting(conn, employer, seen, closed_run=ordinary, title="Ordinary")
    open_ = _posting(conn, employer, seen, title="Open")
    this_run = _run(conn, 32, state="running")

    answer = noroute.restore(conn, this_run, everything=False)

    assert [(r["employer_id"], r["restored"], r["posting_ids"]) for r in answer] == \
        [(employer, 1, [held])]
    assert _closed_runs(conn, [held, closed_again, same_run, plain, open_]) == {
        held: None, closed_again: ordinary, same_run: ended_run, plain: ordinary,
        open_: None}
    assert _restored_events(conn) == [(this_run, held, employer, "route back", None, None)]
    assert tuple(conn.execute(
        "SELECT first_seen_run, last_seen_run FROM posting WHERE id = ?",
        (held,)).fetchone()) == (seen, later_seen)


def test_t19_restore_with_the_switch_off_reopens_every_held_row(conn):
    """With the switch off every posting the rule holds comes back, whatever its
    employer's route: no source, a disabled employer, a route back. A posting closed by
    the ordinary rule stays closed."""
    seen = _run(conn, 0)
    later_seen = _run(conn, 1)
    ended_run = _run(conn, 30)
    _other_postings(conn, seen)
    no_source = _employer(conn, "no-source")
    employer_off = _employer_with(conn, "employer-off", employer_enabled=0)
    back = _employer_with(conn, "back")
    held = [_ended_by_rule(conn, employer, seen, ended_run, f"Held {employer}")
            for employer in (no_source, employer_off, back)]
    conn.execute("UPDATE posting SET last_seen_run = ? WHERE id = ?", (later_seen, held[0]))
    conn.commit()
    plain = _posting(conn, no_source, seen, closed_run=ended_run, title="Ordinary")
    this_run = _run(conn, 31, state="running")

    answer = noroute.restore(conn, this_run, everything=True)

    assert sorted(p for r in answer for p in r["posting_ids"]) == held
    assert {r["why"] for r in answer} == {"rule switched off"}
    assert _closed_runs(conn, [*held, plain]) == {**{p: None for p in held},
                                                  plain: ended_run}
    assert _restored_events(conn) == [
        (this_run, posting, employer, "rule switched off", None, None)
        for posting, employer in zip(held, (no_source, employer_off, back))]
    assert _held(conn) == []
    assert tuple(conn.execute(
        "SELECT first_seen_run, last_seen_run FROM posting WHERE id = ?",
        (held[0],)).fetchone()) == (seen, later_seen)


def test_restore_answers_one_row_per_employer_in_name_order(conn):
    """Two employers back, inserted in the reverse of their name order, with two and
    three held postings: one row each, with the recorded keys, the count, and the
    posting ids in id order."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    b = _employer_with(conn, "b")
    a = _employer_with(conn, "a")
    b_postings = [_ended_by_rule(conn, b, seen, ended_run, f"b{n}") for n in range(2)]
    a_postings = [_ended_by_rule(conn, a, seen, ended_run, f"a{n}") for n in range(3)]
    this_run = _run(conn, 31, state="running")

    answer = noroute.restore(conn, this_run, everything=False)

    assert [tuple(row) for row in answer] == [noroute.RESTORED_KEYS] * 2
    assert answer == [
        {"employer_id": a, "display_name": "Employer a", "restored": 3,
         "why": "route back", "posting_ids": a_postings},
        {"employer_id": b, "display_name": "Employer b", "restored": 2,
         "why": "route back", "posting_ids": b_postings},
    ]
    assert len(_restored_events(conn)) == 5


def test_a_second_restore_restores_nothing(conn, monkeypatch):
    """A reopened posting is no longer held, so the next run's restore finds nothing,
    writes nothing, does not call `_reopen` and opens no write at all."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employer = _employer_with(conn, "back")
    _ended_by_rule(conn, employer, seen, ended_run, "Held")
    assert len(noroute.restore(conn, _run(conn, 31), everything=False)) == 1
    events = _restored_events(conn)
    changes = conn.total_changes

    def no_reopen(connection, posting_ids):
        raise AssertionError(f"_reopen called with {posting_ids!r}")

    monkeypatch.setattr(noroute, "_reopen", no_reopen)
    assert noroute.restore(conn, _run(conn, 32, state="running"), everything=True) == []
    assert _restored_events(conn) == events
    assert conn.total_changes == changes + 1     # the run row inserted above, nothing else
    assert not conn.in_transaction


def test_restore_commits_once_at_its_end(conn):
    """After `restore` returns, a rollback on the same connection undoes nothing."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employer = _employer_with(conn, "back")
    held = _ended_by_rule(conn, employer, seen, ended_run, "Held")
    this_run = _run(conn, 31, state="running")

    noroute.restore(conn, this_run, everything=False)
    conn.rollback()

    assert _closed_runs(conn, [held]) == {held: None}
    assert _restored_events(conn) == [(this_run, held, employer, "route back", None, None)]


def test_restore_inserts_the_events_then_reopens_and_commits_nothing_before(conn,
                                                                             monkeypatch):
    """`_reopen` is called once the `restored` events are inserted and before any
    commit: when it raises, `restore` lets the error out, and the caller's rollback
    leaves no `restored` event and every posting still held."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employer = _employer_with(conn, "back")
    held = [_ended_by_rule(conn, employer, seen, ended_run, f"Held {n}") for n in range(2)]
    this_run = _run(conn, 31, state="running")
    seen_by_reopen = {}

    def failing_reopen(connection, posting_ids):
        seen_by_reopen["events"] = _restored_events(connection)
        seen_by_reopen["held"] = _held(connection)
        seen_by_reopen["posting_ids"] = sorted(posting_ids)
        raise RuntimeError("reopen failed half way")

    monkeypatch.setattr(noroute, "_reopen", failing_reopen)
    with pytest.raises(RuntimeError, match="reopen failed half way"):
        noroute.restore(conn, this_run, everything=False)
    assert seen_by_reopen == {
        "events": [(this_run, posting, employer, "route back", None, None)
                   for posting in held],
        "held": held,
        "posting_ids": held,
    }
    conn.rollback()

    assert _restored_events(conn) == []
    assert _held(conn) == held
    assert _closed_runs(conn, held) == {posting: ended_run for posting in held}


def test_restore_without_the_event_table_restores_nothing(tmp_path):
    """A database without `no_route_event` (no writing open since the deployment): the
    rule never ended anything, so there is nothing to restore, and no error."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(_schema_without_no_route())
        conn.executescript("""
            INSERT INTO employer (id, key, display_name) VALUES (1, 'a', 'Employer a');
            INSERT INTO source (id, employer_id, platform, identifier, verified_on, enabled)
              VALUES (1, 1, 'greenhouse', 'a.example.invalid', '2026-08-01', 1);
            INSERT INTO run (id, started_at, trigger, state)
              VALUES (1, '2026-09-01T05:00:00+00:00', 'schedule', 'finished');
            INSERT INTO run (id, started_at, trigger, state)
              VALUES (2, '2026-09-02T05:00:00+00:00', 'schedule', 'running');
            INSERT INTO posting (id, employer_id, title, title_norm, first_seen_run,
                                 last_seen_run, closed_run)
              VALUES (1, 1, 'Engineer', 'engineer', 1, 1, 1);
        """)
        conn.commit()
        assert noroute.restore(conn, 2, everything=False) == []
        assert noroute.restore(conn, 2, everything=True) == []
        assert conn.execute("SELECT closed_run FROM posting WHERE id = 1").fetchone()[0] == 1
        assert not conn.in_transaction
    finally:
        conn.close()


def test_restore_orders_employers_of_one_name_by_id(conn):
    """Two employers back under the same display name: a row each, the older first."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    first = _employer_with(conn, "same-1")
    second = _employer_with(conn, "same-2")
    conn.execute("UPDATE employer SET display_name = 'Employer same' WHERE id IN (?, ?)",
                 (first, second))
    conn.commit()
    _ended_by_rule(conn, second, seen, ended_run, "Second's")
    _ended_by_rule(conn, first, seen, ended_run, "First's")

    answer = noroute.restore(conn, _run(conn, 31, state="running"), everything=False)

    assert [(r["employer_id"], r["display_name"], r["restored"]) for r in answer] == \
        [(first, "Employer same", 1), (second, "Employer same", 1)]


# ===================================================================================
# The end step, noroute.close_out: the state of the run, the limit, the endings of the
# due employers, the notices written after them, all in one transaction; and the
# answer of a run whose rule raised, noroute.failed.

WHY_ENDED = "no enabled and verified source"


def _waiting(conn, plan: dict[str, tuple[int, int]]) -> tuple[dict[str, int], int]:
    """Employers with no route, all polled for the last time in one run on DAY0 (the
    anchor), their source then switched off, and listed on a number of noticed dates
    since: one finished scheduled run per date, days 1, 2 and so on. `plan` maps a key
    to (open postings, noticed dates). Returns ({key: employer_id}, anchor)."""
    _other_postings(conn, _run(conn, 0, hour=3))
    anchor = _run(conn, 0)
    ids = {}
    for key, (postings, _dates) in plan.items():
        employer = _employer(conn, key)
        source = _source(conn, employer)
        _poll(conn, anchor, source)
        for n in range(postings):
            _posting(conn, employer, anchor, title=f"{key} {n}")
        conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (source,))
        conn.commit()
        ids[key] = employer
    for day in range(1, max((d for _p, d in plan.values()), default=0) + 1):
        run_id = _run(conn, day)
        for key, (postings, dates) in plan.items():
            if day <= dates:
                _notice(conn, run_id, ids[key], anchor, open_count=postings)
    return ids, anchor


def _ended_events(conn) -> list[tuple]:
    """Every `ended` event, as (run_id, posting_id, employer_id, why, anchor_run,
    run_days), in posting order."""
    return [tuple(r) for r in conn.execute(
        """SELECT run_id, posting_id, employer_id, why, anchor_run, run_days
           FROM no_route_event WHERE kind = 'ended' ORDER BY posting_id, id""")]


def _notices_of(conn, run_id: int) -> list[tuple]:
    """The notices of run `run_id`, as (run_id, employer_id, anchor_run, open_count),
    in employer order."""
    return [tuple(r) for r in conn.execute(
        """SELECT run_id, employer_id, anchor_run, open_count FROM no_route_notice
           WHERE run_id = ? ORDER BY employer_id""", (run_id,))]


def _postings_of(conn, employer_id: int) -> list[int]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM posting WHERE employer_id = ? ORDER BY id", (employer_id,))]


def _closed_run_of(conn, employer_id: int) -> set:
    """The distinct `closed_run` values of the employer's postings."""
    return {r[0] for r in conn.execute(
        "SELECT closed_run FROM posting WHERE employer_id = ?", (employer_id,))}


def _report_pending(employer_id: int, key: str, open_count: int, d: int,
                    due: bool, last_polled: str | None = None) -> dict:
    return {"employer_id": employer_id, "display_name": f"Employer {key}",
            "open_count": open_count, "last_polled": last_polled or _day(0), "d": d,
            "due": due}


def _close(conn, run_id: int, restored=(), act: bool = True, defer: bool = False) -> dict:
    return noroute.close_out(conn, run_id, list(restored), act=act, defer=defer)


def test_t8_six_due_postings_over_a_limit_of_five_end_none_and_are_held(conn,
                                                                       monkeypatch):
    """Two due employers hold 3 open postings each: neither alone is over the limit of
    5, together they are, so nothing is ended. Every listed employer, due or not, gets
    its notice, and the due ones read "28 of 28"."""
    monkeypatch.setattr(noroute, "LIMIT", 5)
    ids, anchor = _waiting(conn, {"a": (3, 28), "b": (3, 30), "w": (2, 5)})
    this_run = _run(conn, 40, state="running")

    answer = _close(conn, this_run)

    assert tuple(answer) == noroute.REPORT_KEYS
    assert answer == {
        "state": "held", "ended": [], "restored": [],
        "pending": [_report_pending(ids["a"], "a", 3, 28, True),
                    _report_pending(ids["b"], "b", 3, 28, True),
                    _report_pending(ids["w"], "w", 2, 6, False)],
        "held_total": 6, "without_route": 8, "limit": 5, "wait_days": 28,
        "failed_step": None, "error": None}
    assert _ended_events(conn) == []
    assert all(_closed_run_of(conn, e) == {None} for e in ids.values())
    assert _notices_of(conn, this_run) == [(this_run, ids["a"], anchor, 3),
                                           (this_run, ids["b"], anchor, 3),
                                           (this_run, ids["w"], anchor, 2)]
    assert not conn.in_transaction


def test_t8_exactly_the_limit_is_ended(conn, monkeypatch):
    """Two due employers hold 2 and 3 open postings, exactly the limit of 5: both are
    ended. A waiting employer's 4 open postings are not due, so they do not count
    against the limit; they stay open and get the run's only notice."""
    monkeypatch.setattr(noroute, "LIMIT", 5)
    ids, anchor = _waiting(conn, {"a": (2, 28), "b": (3, 30), "w": (4, 5)})
    later_seen = conn.execute(
        "SELECT id FROM run WHERE started_at LIKE ?", (f"{_day(2)}%",)).fetchone()[0]
    conn.execute("UPDATE posting SET last_seen_run = ? WHERE employer_id = ?",
                 (later_seen, ids["a"]))
    conn.commit()
    filler = conn.execute("SELECT id FROM employer WHERE key = 'filler'").fetchone()[0]
    this_run = _run(conn, 40, state="running")

    answer = _close(conn, this_run)

    assert tuple(answer) == noroute.REPORT_KEYS
    assert [tuple(row) for row in answer["ended"]] == [noroute.ENDED_KEYS] * 2
    assert answer == {
        "state": "acted",
        "ended": [{"employer_id": ids["a"], "display_name": "Employer a", "count": 2,
                   "last_seen": _day(2), "last_polled": _day(0), "why": WHY_ENDED,
                   "triaged": []},
                  {"employer_id": ids["b"], "display_name": "Employer b", "count": 3,
                   "last_seen": _day(0), "last_polled": _day(0), "why": WHY_ENDED,
                   "triaged": []}],
        "restored": [],
        "pending": [_report_pending(ids["w"], "w", 4, 6, False)],
        "held_total": 0, "without_route": 9, "limit": 5, "wait_days": 28,
        "failed_step": None, "error": None}
    assert [tuple(row) for row in answer["pending"]] == [noroute.REPORT_PENDING_KEYS]
    assert _ended_events(conn) == [
        *[(this_run, p, ids["a"], WHY_ENDED, anchor, 28)
          for p in _postings_of(conn, ids["a"])],
        *[(this_run, p, ids["b"], WHY_ENDED, anchor, 30)
          for p in _postings_of(conn, ids["b"])],
    ]
    assert _closed_run_of(conn, ids["a"]) == _closed_run_of(conn, ids["b"]) == {this_run}
    assert _closed_run_of(conn, ids["w"]) == {None}
    assert _closed_run_of(conn, filler) == {None}
    assert _notices_of(conn, this_run) == [(this_run, ids["w"], anchor, 4)]
    assert not conn.in_transaction


@pytest.mark.parametrize("trigger", ["manual", "web"])
def test_t3_a_run_not_scheduled_writes_no_notice_and_ends_nothing(conn, trigger):
    """A due employer is not ended by a manual or web run, and no notice is written.
    The run still lists both employers, with the number of dates counted before it and
    no +1, since it adds no date."""
    ids, _anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    this_run = _run(conn, 40, trigger=trigger, state="running")
    changes = conn.total_changes

    answer = _close(conn, this_run)

    assert answer == {
        "state": "not_scheduled", "ended": [], "restored": [],
        "pending": [_report_pending(ids["a"], "a", 2, 28, True),
                    _report_pending(ids["w"], "w", 1, 5, False)],
        "held_total": 0, "without_route": 3, "limit": 750, "wait_days": 28,
        "failed_step": None, "error": None}
    assert _ended_events(conn) == []
    assert _notices_of(conn, this_run) == []
    assert conn.total_changes == changes
    assert not conn.in_transaction


def test_t19_close_out_with_the_switch_off_ends_nothing_and_lists_nothing(conn):
    """With the switch off a scheduled run ends no due employer, writes no notice and
    reports no pending row and no day-1 total."""
    ids, _anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    this_run = _run(conn, 40, state="running")
    changes = conn.total_changes

    answer = _close(conn, this_run, act=False)

    assert answer == {
        "state": "off", "ended": [], "restored": [], "pending": [], "held_total": 0,
        "without_route": None, "limit": 750, "wait_days": 28, "failed_step": None,
        "error": None}
    assert _ended_events(conn) == []
    assert _notices_of(conn, this_run) == []
    assert all(_closed_run_of(conn, e) == {None} for e in ids.values())
    assert conn.total_changes == changes
    assert not conn.in_transaction


@pytest.mark.parametrize("act, trigger, defer, state", [
    (False, "manual", True, "off"),
    (False, "schedule", True, "off"),
    (True, "manual", True, "not_scheduled"),
    (True, "schedule", True, "deferred"),
    (True, "schedule", False, "held"),
])
def test_close_out_the_first_state_that_applies_wins(conn, monkeypatch, act, trigger,
                                                    defer, state):
    """Over the limit of 5 with 6 due postings, every run ends nothing; which state it
    reports goes off, then not scheduled, then deferred, then held. Only a held run
    writes notices and reports a held total; only an off run lists nothing."""
    monkeypatch.setattr(noroute, "LIMIT", 5)
    ids, anchor = _waiting(conn, {"a": (6, 28), "w": (1, 5)})
    this_run = _run(conn, 40, trigger=trigger, state="running")

    answer = _close(conn, this_run, act=act, defer=defer)

    assert answer["state"] == state
    assert answer["ended"] == [] and _ended_events(conn) == []
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert answer["held_total"] == (6 if state == "held" else 0)
    plus = 1 if state == "held" else 0
    expected = [] if state == "off" else [_report_pending(ids["a"], "a", 6, 28, True),
                                          _report_pending(ids["w"], "w", 1, 5 + plus,
                                                          False)]
    assert answer["pending"] == expected
    assert answer["without_route"] == (None if state == "off" else 7)
    assert _notices_of(conn, this_run) == ([(this_run, ids["a"], anchor, 6),
                                            (this_run, ids["w"], anchor, 1)]
                                           if state == "held" else [])
    assert not conn.in_transaction


def test_a_deferred_run_ends_nothing_and_the_next_run_that_mails_does(conn):
    """A fully seeded run (`defer`): the due employer, well under the limit, is not
    ended, and no notice is written; the next run that mails ends it."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    deferred = _run(conn, 40, state="running")

    answer = _close(conn, deferred, defer=True)

    assert (answer["state"], answer["ended"], answer["held_total"]) == ("deferred", [], 0)
    assert answer["pending"] == [_report_pending(ids["a"], "a", 2, 28, True)]
    assert _ended_events(conn) == [] and _notices_of(conn, deferred) == []
    _finish(conn, deferred)
    following = _run(conn, 41, state="running")
    answer = _close(conn, following)
    assert answer["state"] == "acted"
    assert [(r["employer_id"], r["count"]) for r in answer["ended"]] == [(ids["a"], 2)]
    assert _closed_run_of(conn, ids["a"]) == {following}


def test_t3_three_scheduled_runs_on_one_new_date_show_4_4_4(conn):
    """With 3 earlier noticed dates, three scheduled runs on one new date count 3, 4
    and 4, and each shows "listed on 4 run days": the first adds its own date, the
    later two find it already counted. Each writes its notice."""
    ids, anchor = _waiting(conn, {"a": (2, 3)})
    counts, shown = [], []
    for hour in (5, 11, 17):
        run_id = _run(conn, 4, hour=hour, state="running")
        counts.append(_pending(noroute.status(conn, run_id=run_id), ids["a"])["days"])
        answer = _close(conn, run_id)
        assert (answer["state"], answer["ended"]) == ("acted", [])
        shown.append([(r["employer_id"], r["d"], r["due"]) for r in answer["pending"]])
        assert _notices_of(conn, run_id) == [(run_id, ids["a"], anchor, 2)]
        _finish(conn, run_id)
    assert counts == [3, 4, 4]
    assert shown == [[(ids["a"], 4, False)]] * 3


def _after_an_unfinished_run(conn, state: str) -> None:
    """With 3 earlier noticed dates, a scheduled run on a new date writes its notice and
    is then left in `state`, never finished: its date is not counted. The next
    scheduled run that date still counts 3 and shows "listed on 4 run days", not 3."""
    ids, anchor = _waiting(conn, {"a": (2, 3)})
    unfinished = _run(conn, 4, hour=5, state="running")
    _close(conn, unfinished)
    assert _notices_of(conn, unfinished) == [(unfinished, ids["a"], anchor, 2)]
    conn.execute("UPDATE run SET state = ? WHERE id = ?", (state, unfinished))
    conn.commit()

    later = _run(conn, 4, hour=11, state="running")
    assert _pending(noroute.status(conn, run_id=later), ids["a"])["days"] == 3
    answer = _close(conn, later)
    assert (answer["state"], answer["ended"]) == ("acted", [])
    assert [(r["employer_id"], r["d"]) for r in answer["pending"]] == [(ids["a"], 4)]


def test_t3_a_notice_of_a_failed_run_does_not_count_the_date(conn):
    """A run that wrote its notice and then failed leaves its date uncounted."""
    _after_an_unfinished_run(conn, "failed")


def test_t3_a_notice_of_a_running_run_does_not_count_the_date(conn):
    """A run that wrote its notice and is still marked running leaves its date
    uncounted."""
    _after_an_unfinished_run(conn, "running")


def test_t3_on_the_28th_date_the_first_run_lists_and_the_second_ends(conn):
    """With 27 earlier noticed dates: the first run on the 28th date shows "28 of 28"
    and ends nothing; the second run that date ends the employer and writes no notice
    for it; a third finds nothing to list."""
    ids, anchor = _waiting(conn, {"a": (2, 27)})

    first = _run(conn, 28, hour=5, state="running")
    answer = _close(conn, first)
    assert (answer["state"], answer["ended"]) == ("acted", [])
    assert answer["pending"] == [_report_pending(ids["a"], "a", 2, 28, False)]
    assert _notices_of(conn, first) == [(first, ids["a"], anchor, 2)]
    _finish(conn, first)

    second = _run(conn, 28, hour=11, state="running")
    answer = _close(conn, second)
    assert [(r["employer_id"], r["count"]) for r in answer["ended"]] == [(ids["a"], 2)]
    assert answer["pending"] == []
    assert _notices_of(conn, second) == []
    assert _ended_events(conn) == [(second, p, ids["a"], WHY_ENDED, anchor, 28)
                                   for p in _postings_of(conn, ids["a"])]
    _finish(conn, second)

    third = _run(conn, 28, hour=17, state="running")
    answer = _close(conn, third)
    assert (answer["ended"], answer["pending"], answer["without_route"]) == ([], [], 0)
    assert _notices_of(conn, third) == []
    assert len(_ended_events(conn)) == 2


def test_t12_duplicates_and_triaged_rows_are_ended_like_the_others(conn):
    """A due employer holds an original, its duplicate and two triaged postings: all
    four are ended, `dup_of` is kept, the triaged ones are named with their stage, and
    the triage tables are untouched. A third triaged posting, closed by the ordinary
    rule before, keeps its closure and is neither ended nor named. Another employer,
    still polled, holds a duplicate of that original: it is not ended. The route then
    comes back: the duplicate pair is restored together, and once the ordinary rule
    closes one of them again the rule no longer holds it."""
    ids, anchor = _waiting(conn, {"a": (0, 28)})
    a = ids["a"]
    original = _posting(conn, a, anchor, title="Original")
    duplicate = _posting(conn, a, anchor, title="Duplicate")
    triaged_1 = _posting(conn, a, anchor, title="Triaged one")
    triaged_2 = _posting(conn, a, anchor, title="Triaged two")
    earlier = _run(conn, 1, hour=9)
    closed_before = _posting(conn, a, anchor, closed_run=earlier, title="Closed before")
    polled = _employer_with(conn, "polled")
    elsewhere = _posting(conn, polled, anchor, title="Elsewhere")
    conn.execute("UPDATE posting SET dup_of = ? WHERE id IN (?, ?)",
                 (original, duplicate, elsewhere))
    for posting, stage in ((triaged_2, "interview"), (closed_before, "rejected"),
                           (triaged_1, "applied")):
        conn.execute("INSERT INTO triage (posting_id, state, decided_at) VALUES (?,?,?)",
                     (posting, stage, "2026-09-02T09:00:00Z"))
        conn.execute("INSERT INTO triage_event (posting_id, state, at) VALUES (?,?,?)",
                     (posting, stage, "2026-09-02T09:00:00Z"))
    conn.commit()
    triage_before = [tuple(r) for r in conn.execute("SELECT * FROM triage ORDER BY 1")]
    events_before = [tuple(r) for r in conn.execute(
        "SELECT * FROM triage_event ORDER BY 1")]
    this_run = _run(conn, 40, state="running")

    answer = _close(conn, this_run)

    assert [(r["employer_id"], r["count"], r["triaged"]) for r in answer["ended"]] == [
        (a, 4, [{"title": "Triaged one", "state": "applied"},
                {"title": "Triaged two", "state": "interview"}])]
    assert _closed_run_of(conn, a) == {this_run, earlier}
    assert _closed_runs(conn, [closed_before]) == {closed_before: earlier}
    assert [r[1] for r in _ended_events(conn)] == [original, duplicate, triaged_1,
                                                   triaged_2]
    assert tuple(conn.execute("SELECT dup_of FROM posting WHERE id = ?",
                              (duplicate,)).fetchone()) == (original,)
    assert tuple(conn.execute("SELECT closed_run, dup_of FROM posting WHERE id = ?",
                              (elsewhere,)).fetchone()) == (None, original)
    assert [tuple(r) for r in conn.execute("SELECT * FROM triage ORDER BY 1")] == \
        triage_before
    assert [tuple(r) for r in conn.execute("SELECT * FROM triage_event ORDER BY 1")] == \
        events_before
    _finish(conn, this_run)

    _source(conn, a, identifier="back.example.invalid")
    back = _run(conn, 41, state="running")
    restored = noroute.restore(conn, back, everything=False)
    assert [(r["employer_id"], r["posting_ids"]) for r in restored] == [
        (a, [original, duplicate, triaged_1, triaged_2])]
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (back, duplicate))
    conn.commit()
    assert _held(conn) == []


def test_close_out_reports_how_many_restored_rows_this_run_closed_again(conn):
    """Two employers had rows restored in this run; the ordinary rule then closed two
    of one employer's in the same run, and a posting nobody restored. `closed_again`
    counts, per restored row, its own postings closed in this run, whatever the
    switch."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    _other_postings(conn, seen)
    a = _employer_with(conn, "a")
    b = _employer_with(conn, "b")
    a_held = [_ended_by_rule(conn, a, seen, ended_run, f"a{n}") for n in range(3)]
    _ended_by_rule(conn, b, seen, ended_run, "b0")
    unrelated = _posting(conn, a, seen, title="Never ended")
    this_run = _run(conn, 31, state="running")
    restored = noroute.restore(conn, this_run, everything=False)
    conn.execute("UPDATE posting SET closed_run = ? WHERE id IN (?, ?, ?)",
                 (this_run, a_held[0], a_held[2], unrelated))
    conn.commit()

    for act in (True, False):
        answer = _close(conn, this_run, restored, act=act)
        assert [tuple(r) for r in answer["restored"]] == \
            [(*noroute.RESTORED_KEYS, "closed_again")] * 2
        assert answer["restored"] == [{**restored[0], "closed_again": 2},
                                      {**restored[1], "closed_again": 0}]
    assert [r["employer_id"] for r in restored] == [a, b]


def test_close_out_commits_once_at_its_end(conn):
    """After `close_out` returns, a rollback on the same connection undoes nothing."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    this_run = _run(conn, 40, state="running")

    _close(conn, this_run)
    conn.rollback()

    assert len(_ended_events(conn)) == 2
    assert _closed_run_of(conn, ids["a"]) == {this_run}
    assert _notices_of(conn, this_run) == [(this_run, ids["w"], anchor, 1)]


def test_close_out_ends_first_then_writes_notices_and_commits_nothing_before(
        conn, monkeypatch):
    """`_write_notices` is called once the endings are done and before any commit, with
    the employers still holding open postings; when it raises, `close_out` lets the
    error out and the caller's rollback leaves no ended event, no posting closed by the
    step and no notice."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    this_run = _run(conn, 40, state="running")
    seen = {}

    def failing_notices(connection, run_id, rows):
        seen["run_id"] = run_id
        seen["rows"] = [(r["employer_id"], r["anchor_run"], r["open_count"]) for r in rows]
        seen["events"] = len(_ended_events(connection))
        seen["closed"] = _closed_run_of(connection, ids["a"])
        seen["in_transaction"] = connection.in_transaction
        raise RuntimeError("notices failed")

    monkeypatch.setattr(noroute, "_write_notices", failing_notices)
    with pytest.raises(RuntimeError, match="notices failed"):
        _close(conn, this_run)
    assert seen == {"run_id": this_run, "rows": [(ids["w"], anchor, 1)], "events": 2,
                    "closed": {this_run}, "in_transaction": True}
    conn.rollback()

    assert _ended_events(conn) == []
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert conn.execute("SELECT count(*) FROM no_route_notice WHERE run_id = ?",
                        (this_run,)).fetchone()[0] == 0


def test_the_digest_number_counts_no_date_noticed_before_the_anchor(conn):
    """The employer was listed by a run early on a date, then polled later that date
    (the anchor moves there), then lost its route. A third run that date counts 0
    and shows 1: the notice before the anchor does not make its date counted."""
    employer = _employer(conn, "a")
    source = _source(conn, employer)
    first = _run(conn, 0)
    _poll(conn, first, source)
    _posting(conn, employer, first)
    noticed = _run(conn, 5, hour=5)
    _notice(conn, noticed, employer, first)
    polled = _run(conn, 5, hour=8)
    _poll(conn, polled, source)
    conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (source,))
    conn.commit()
    this_run = _run(conn, 5, hour=11, state="running")

    answer = _close(conn, this_run)

    assert answer["pending"] == [_report_pending(employer, "a", 1, 1, False,
                                                 last_polled=_day(5))]
    assert _notices_of(conn, this_run) == [(this_run, employer, polled, 1)]


def test_failed_answers_the_failed_shape(conn, monkeypatch):
    """The answer of a run whose rule raised: exactly the report keys, nothing ended or
    pending, the restored rows with `closed_again` unknown, and the error."""
    restored = [{"employer_id": 7, "display_name": "Employer x", "restored": 2,
                 "why": "route back", "posting_ids": [3, 4]},
                {"employer_id": 9, "display_name": "Employer y", "restored": 1,
                 "why": "route back", "posting_ids": [8]}]

    answer = noroute.failed("end", RuntimeError("disk is full"), restored)

    assert tuple(answer) == noroute.REPORT_KEYS
    assert answer == {
        "state": "failed", "ended": [],
        "restored": [{**restored[0], "closed_again": None},
                     {**restored[1], "closed_again": None}],
        "pending": [], "held_total": 0, "without_route": None, "limit": 750,
        "wait_days": 28, "failed_step": "end", "error": "RuntimeError: disk is full"}
    assert [tuple(row) for row in answer["restored"]] \
        == [(*noroute.RESTORED_KEYS, "closed_again")] * 2
    answer = noroute.failed("restore", ValueError("no such table"), [])
    assert tuple(answer) == noroute.REPORT_KEYS
    assert (answer["state"], answer["restored"], answer["failed_step"], answer["error"]) \
        == ("failed", [], "restore", "ValueError: no such table")
    monkeypatch.setattr(noroute, "LIMIT", 5)
    monkeypatch.setattr(noroute, "WAIT_DAYS", 3)
    answer = noroute.failed("end", RuntimeError("x"), [])
    assert (answer["limit"], answer["wait_days"]) == (5, 3)


def test_failed_puts_a_message_of_several_lines_on_one_line():
    """An exception message with a newline: every run of whitespace becomes one space,
    so the failure line of the digest is not split."""
    answer = noroute.failed("end", ValueError("line one\nline two"), [])

    assert answer["error"] == "ValueError: line one line two"
    _at(_lines(_digest(answer)), [
        "NO-ROUTE RULE FAILED in this run, at the end step: ValueError: line one line "
        "two",
        "  The rule ended nothing in this run.",
        "  Every source was polled as usual. The next run tries again.",
        "",
    ], then="SOURCE HEALTH")


# --- the run: the restore step before the polls, the end step after close_missing ----
#
# Through `run.execute_in`, with stand-in adapters registered for invented platforms.
# The run under test starts now, so every date the helpers above write is behind it.

def _config(tmp_path, enabled: bool | None = None):
    """A configuration with no rules; `enabled` sets `no_route.enabled` when given."""
    settings = {} if enabled is None else {"no_route": {"enabled": enabled}}
    return config_mod.Config(root=tmp_path, settings=settings,
                             rules={"profile": {}, "rules": []}, profile_doc={})


def _adapter(platform: str, answer, incomplete: bool = False):
    """A stand-in adapter class for `platform`. `fetch` returns the RawPostings in
    `answer`, or raises `answer` when it is an exception; `incomplete` makes the poll
    `partial`. The `open_keys` each instance was handed are kept in `seen`."""
    class _Adapter:
        seen: list = []

        def __init__(self):
            self.notes = []
            self.incomplete = False

        def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
            type(self).seen.append(set(self.open_keys))
            if isinstance(answer, BaseException):
                raise answer
            self.incomplete = incomplete
            return list(answer)

    _Adapter.platform = platform
    return _Adapter


class _Reporter:
    """Keeps the notes a run makes; the progress lines are dropped."""

    def __init__(self):
        self.notes = []

    def source(self, *args, **kwargs):
        pass

    def progress(self, *args, **kwargs):
        pass

    def note(self, text):
        self.notes.append(text)


def _routed(conn, key: str, platform: str, postings=(), seen_run: int | None = None,
            enabled: int = 1, employer_id: int | None = None) -> tuple[int, int, dict]:
    """A verified source on `platform` (for a new employer `key`, or for
    `employer_id`), with one posting per (title, location) in `postings`, each sighted
    by that source in `seen_run` under the key `{key}-{n}`. Returns (employer_id,
    source_id, {platform key: posting id})."""
    employer = employer_id if employer_id is not None else _employer(conn, key)
    source = conn.execute(
        """INSERT INTO source (employer_id, platform, identifier, verified_on, enabled)
           VALUES (?,?,?,?,?)""",
        (employer, platform, f"{key}.example.invalid", "2026-08-01", enabled)).lastrowid
    keys = {}
    for n, (title, location) in enumerate(postings):
        posting = conn.execute(
            """INSERT INTO posting (employer_id, title, title_norm, location,
                                    location_norm, url, first_seen_run, last_seen_run)
               VALUES (?,?,?,?,?,?,?,?)""",
            (employer, title, run_mod.normalise(title), location,
             run_mod.normalise(location), f"https://{key}.example.invalid/{n}",
             seen_run, seen_run)).lastrowid
        conn.execute(
            """INSERT INTO sighting (run_id, source_id, posting_id, platform_key,
                                     content_hash) VALUES (?,?,?,?,?)""",
            (seen_run, source, posting, f"{key}-{n}", "0" * 32))
        keys[f"{key}-{n}"] = posting
    conn.commit()
    return employer, source, keys


def _end_by_rule(conn, run_id: int, employer_id: int, posting_ids) -> None:
    """The rule ended `posting_ids` in `run_id`: closed there, with an `ended` event."""
    for posting in posting_ids:
        conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (run_id, posting))
        _event(conn, run_id, posting, employer_id)
    conn.commit()


def _route_back(conn, seen_run: int, ended_run: int, platform: str = "nrback"):
    """Employer `back`: two postings sighted by its source in `seen_run`, ended by the
    rule in `ended_run`, and its source enabled and verified again since. Returns
    (employer_id, [posting ids])."""
    employer, _source_id, keys = _routed(
        conn, "back", platform, [("Welder", "Cork"), ("Nurse", "Cork")], seen_run)
    _end_by_rule(conn, ended_run, employer, keys.values())
    return employer, sorted(keys.values())


def _scheduled(conn, tmp_path, enabled: bool | None = None, reporter=None):
    """Start a scheduled run now and carry it out. Returns (run_id, report)."""
    run_id = run_mod.start_run(conn, "schedule", False)
    report = run_mod.execute_in(conn, _config(tmp_path, enabled), run_id,
                                reporter=reporter)
    return run_id, report


def _run_state(conn, run_id: int) -> str:
    return conn.execute("SELECT state FROM run WHERE id = ?", (run_id,)).fetchone()[0]


def _events_of(conn, run_id: int) -> list[tuple]:
    """The events of run `run_id`, as (kind, posting_id), in posting order."""
    return [tuple(r) for r in conn.execute(
        "SELECT kind, posting_id FROM no_route_event WHERE run_id = ? "
        "ORDER BY posting_id, id", (run_id,))]


def _no_route_notes(reporter) -> list[str]:
    return [note for note in reporter.notes if "no-route" in note]


def test_t1_a_scheduled_run_ends_the_due_employer_and_counts_it_apart_from_closed(
        conn, tmp_path, monkeypatch):
    """28 noticed dates behind a scheduled run: the employer's open postings get
    `closed_run` = this run and one `ended` event each, after `close_missing`, whose
    own count stays its own. The employer still waiting gets its notice; a posting
    the rule holds for an employer still without a route stays held."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    held_employer = _employer(conn, "held")
    held = _ended_by_rule(conn, held_employer, anchor, anchor, "Held Role")
    _employer_id, _source_id, plain = _routed(
        conn, "plain", "nrplain", [("Chef", "Rome"), ("Baker", "Rome")], anchor)
    monkeypatch.setitem(run_mod.ADAPTERS, "nrplain", _adapter(
        "nrplain", [RawPosting(platform_key="plain-0", title="Chef", location="Rome")]))
    reporter = _Reporter()

    run_id, report = _scheduled(conn, tmp_path, reporter=reporter)

    ended = _postings_of(conn, ids["a"])
    assert _closed_run_of(conn, ids["a"]) == {run_id}
    assert [e for e in _ended_events(conn) if e[0] == run_id] == [
        (run_id, posting, ids["a"], WHY_ENDED, anchor, 28) for posting in ended]
    assert _events_of(conn, run_id) == [("ended", posting) for posting in ended]
    assert report["closed"] == 1
    assert _closed_runs(conn, plain.values()) == {plain["plain-0"]: None,
                                                  plain["plain-1"]: run_id}
    assert report["no_route"]["state"] == "acted"
    assert [(e["employer_id"], e["count"]) for e in report["no_route"]["ended"]] == [
        (ids["a"], 2)]
    assert _closed_run_of(conn, ids["w"]) == {None}
    assert _notices_of(conn, run_id) == [(run_id, ids["w"], anchor, 1)]
    assert _closed_runs(conn, [held]) == {held: anchor}
    assert _restored_events(conn) == []
    assert _run_state(conn, run_id) == "finished"
    assert _no_route_notes(reporter) == []


def test_with_the_switch_off_a_run_restores_every_held_row_and_ends_nothing(
        conn, tmp_path):
    """`no_route.enabled: false`: the due employer is not ended and nothing is noticed;
    every posting the rule holds is reopened, for an employer still without a route
    too, before NOT WATCHED is read."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    held_employer = _employer(conn, "held")
    held = _ended_by_rule(conn, held_employer, anchor, anchor, "Held Role")

    reporter = _Reporter()

    run_id, report = _scheduled(conn, tmp_path, enabled=False, reporter=reporter)

    assert report["no_route"]["state"] == "off"
    assert _no_route_notes(reporter) == []
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert _notices_of(conn, run_id) == []
    assert _events_of(conn, run_id) == [("restored", held)]
    assert _restored_events(conn) == [
        (run_id, held, held_employer, "rule switched off", None, None)]
    assert _closed_runs(conn, [held]) == {held: None}
    assert [(r["employer_id"], r["why"], r["closed_again"])
            for r in report["no_route"]["restored"]] == [
        (held_employer, "rule switched off", 0)]
    assert [(u["key"], u["open_postings"]) for u in report["unwatched"]
            if u["key"] == "held"] == [("held", 1)]


def _scheduled_with(conn, tmp_path, settings: dict, reporter=None):
    """Start a scheduled run now with `settings` as the settings file, and carry it
    out. Returns (run_id, report)."""
    cfg = config_mod.Config(root=tmp_path, settings=settings,
                            rules={"profile": {}, "rules": []}, profile_doc={})
    run_id = run_mod.start_run(conn, "schedule", False)
    return run_id, run_mod.execute_in(conn, cfg, run_id, reporter=reporter)


def _due_and_held(conn) -> tuple[int, int, int]:
    """An employer due (28 noticed dates, two open postings) and a posting the rule
    holds ended for an employer still without a route. Returns (due employer id, held
    employer id, held posting id)."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    held_employer = _employer(conn, "held")
    held = _ended_by_rule(conn, held_employer, anchor, anchor, "Held Role")
    return ids["a"], held_employer, held


def test_a_run_whose_settings_hold_an_unreadable_switch_fails_at_the_restore_step(
        conn, tmp_path):
    """`no_route: 'off'` (a string, not the boolean): the run finishes and says the
    rule failed at the restore step, with the reason. Nothing is ended, although an
    employer is due, and nothing is restored, although the rule holds a posting."""
    due, _held_employer, held = _due_and_held(conn)
    anchor_ended = _closed_runs(conn, [held])[held]
    reporter = _Reporter()

    run_id, report = _scheduled_with(conn, tmp_path, {"no_route": "off"}, reporter)

    assert _run_state(conn, run_id) == "finished"
    assert report["no_route"]["state"] == "failed"
    assert report["no_route"]["failed_step"] == "restore"
    assert report["no_route"]["error"].startswith("ValueError: 'no_route' must be")
    assert report["no_route"]["error"] == f"ValueError: {NOT_A_SWITCH}"
    assert report["no_route"]["ended"] == [] and report["no_route"]["restored"] == []
    assert _closed_run_of(conn, due) == {None}
    assert _closed_runs(conn, [held]) == {held: anchor_ended}
    assert _events_of(conn, run_id) == [] and _notices_of(conn, run_id) == []
    assert _restored_events(conn) == []
    assert _no_route_notes(reporter) == ["no-route rule failed at the restore step"]


def test_a_run_with_a_bare_false_restores_every_held_row_and_ends_nothing(conn,
                                                                          tmp_path):
    due, held_employer, held = _due_and_held(conn)

    run_id, report = _scheduled_with(conn, tmp_path, {"no_route": False})

    assert report["no_route"]["state"] == "off"
    assert _closed_run_of(conn, due) == {None}
    assert _notices_of(conn, run_id) == []
    assert _restored_events(conn) == [
        (run_id, held, held_employer, "rule switched off", None, None)]
    assert _closed_runs(conn, [held]) == {held: None}


def test_a_run_with_a_bare_true_ends_the_due_employer_and_keeps_the_held_row(conn,
                                                                            tmp_path):
    due, _held_employer, held = _due_and_held(conn)
    anchor_ended = _closed_runs(conn, [held])[held]

    run_id, report = _scheduled_with(conn, tmp_path, {"no_route": True})

    assert report["no_route"]["state"] == "acted"
    assert [(e["employer_id"], e["count"]) for e in report["no_route"]["ended"]] == [
        (due, 2)]
    assert _closed_run_of(conn, due) == {run_id}
    assert _closed_runs(conn, [held]) == {held: anchor_ended}
    assert _restored_events(conn) == []


def _set_employer_enabled(conn, employer_id: int, enabled: int) -> None:
    conn.execute("UPDATE employer SET enabled = ? WHERE id = ?", (enabled, employer_id))
    conn.commit()


def test_a_disabled_employer_gets_no_notice_and_its_count_resumes_when_enabled_again(
        conn, tmp_path):
    """ADR-0022. Employers with no route: `w` noticed on 5 dates and `d` on 28 (due),
    both then disabled across three scheduled runs, beside `c`, noticed on 3 dates and
    left enabled. While disabled neither gets a notice and `d` is not ended; `c` does
    get its notices, so the runs do write them. Enabled again, still with no route,
    `w` counts 5 and `d` 28: the disabled period added nothing. The next scheduled run
    ends `d` at once, with no further notice period, and lists `w`."""
    ids, anchor = _waiting(conn, {"w": (1, 5), "d": (2, 28), "c": (1, 3)})
    for key in ("w", "d"):
        _set_employer_enabled(conn, ids[key], 0)

    disabled_runs = []
    for _ in range(3):
        run_id, report = _scheduled(conn, tmp_path)
        disabled_runs.append(run_id)
        assert report["no_route"]["state"] == "acted"
        assert report["no_route"]["ended"] == []
        assert _notices_of(conn, run_id) == [(run_id, ids["c"], anchor, 1)]
    assert _closed_run_of(conn, ids["d"]) == {None}
    assert conn.execute(
        "SELECT count(*) FROM no_route_notice WHERE employer_id IN (?, ?) AND run_id >= ?",
        (ids["w"], ids["d"], disabled_runs[0])).fetchone()[0] == 0

    for key in ("w", "d"):
        _set_employer_enabled(conn, ids[key], 1)
    between = noroute.status(conn)
    assert (_pending(between, ids["w"])["days"], _pending(between, ids["w"])["due"]) == (
        5, False)
    assert (_pending(between, ids["d"])["days"], _pending(between, ids["d"])["due"]) == (
        28, True)
    assert _pending(between, ids["c"])["days"] == 4

    run_id, report = _scheduled(conn, tmp_path)

    assert report["no_route"]["state"] == "acted"
    assert [(e["employer_id"], e["count"]) for e in report["no_route"]["ended"]] == [
        (ids["d"], 2)]
    assert _closed_run_of(conn, ids["d"]) == {run_id}
    assert [e[4:] for e in _ended_events(conn) if e[0] == run_id] == [(anchor, 28)] * 2
    assert _notices_of(conn, run_id) == [(run_id, ids["w"], anchor, 1),
                                         (run_id, ids["c"], anchor, 1)]
    assert [(p["employer_id"], p["d"]) for p in report["no_route"]["pending"]
            if p["employer_id"] == ids["w"]] == [(ids["w"], 6)]


def test_t9_a_fully_seeded_run_ends_nothing_and_the_next_run_ends(conn, tmp_path,
                                                                  monkeypatch):
    """The only polled source records its first postings: the run sends no digest, so
    it defers: nothing ended, no notice. The next run, which mails, ends the
    employer."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    _routed(conn, "fresh", "nrfresh")
    monkeypatch.setitem(run_mod.ADAPTERS, "nrfresh", _adapter(
        "nrfresh", [RawPosting(platform_key="fresh-0", title="Welder")]))

    reporter = _Reporter()

    first, report = _scheduled(conn, tmp_path, reporter=reporter)

    assert report["seeding"] is True and report["new"] == []
    assert report["no_route"]["state"] == "deferred"
    assert _no_route_notes(reporter) == []
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert _events_of(conn, first) == [] and _notices_of(conn, first) == []

    second, report = _scheduled(conn, tmp_path)

    assert report["seeding"] is False
    assert report["no_route"]["state"] == "acted"
    assert _closed_run_of(conn, ids["a"]) == {second}


def test_a_run_that_starts_fully_seeded_but_mails_is_not_deferred(conn, tmp_path,
                                                                 monkeypatch):
    """Every polled source is seeding when the run starts, but one of them errors, so
    the digest is sent all the same (with nothing new): the end step reads the send
    decision taken after the polls, not the seeding flag stored at the start, and
    ends the due employer."""
    ids, _anchor = _waiting(conn, {"a": (2, 28)})
    _routed(conn, "fresh", "nrfresh")
    _routed(conn, "broken", "nrbroken")
    monkeypatch.setitem(run_mod.ADAPTERS, "nrfresh", _adapter(
        "nrfresh", [RawPosting(platform_key="fresh-0", title="Welder")]))
    monkeypatch.setitem(run_mod.ADAPTERS, "nrbroken", _adapter(
        "nrbroken", AdapterError("HTTP 503")))

    run_id, report = _scheduled(conn, tmp_path)

    assert conn.execute("SELECT seeding FROM run WHERE id = ?",
                        (run_id,)).fetchone()[0] == 1
    assert sorted(p["outcome"] for p in report["polls"]) == ["error", "ok"]
    assert report["seeding"] is False and report["new"] == []
    assert report["no_route"]["state"] == "acted"
    assert _closed_run_of(conn, ids["a"]) == {run_id}
    assert [(e["employer_id"], e["count"]) for e in report["no_route"]["ended"]] == [
        (ids["a"], 2)]


def _manual(conn, tmp_path, enabled: bool | None = None, reporter=None):
    """Start a manual run now and carry it out. Returns (run_id, report)."""
    run_id = run_mod.start_run(conn, "manual", False)
    report = run_mod.execute_in(conn, _config(tmp_path, enabled), run_id,
                                reporter=reporter)
    return run_id, report


def test_a_manual_run_restores_a_route_back_and_ends_nothing(conn, tmp_path,
                                                             monkeypatch):
    """The restore step runs whatever the trigger: a manual run reopens the postings of
    an employer whose route is back, while the due employer is not ended and no
    notice is written."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    ended_run = _run(conn, 30)
    employer, postings = _route_back(conn, anchor, ended_run)
    monkeypatch.setitem(run_mod.ADAPTERS, "nrback",
                        _adapter("nrback", AdapterError("HTTP 503")))

    reporter = _Reporter()

    run_id, report = _manual(conn, tmp_path, reporter=reporter)

    assert report["no_route"]["state"] == "not_scheduled"
    assert _no_route_notes(reporter) == []
    assert report["no_route"]["ended"] == []
    assert _closed_runs(conn, postings) == {posting: None for posting in postings}
    assert _restored_events(conn) == [(run_id, posting, employer, "route back", None,
                                       None) for posting in postings]
    assert _events_of(conn, run_id) == [("restored", posting) for posting in postings]
    assert [(r["employer_id"], r["why"]) for r in report["no_route"]["restored"]] == [
        (employer, "route back")]
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert [e for e in _ended_events(conn) if e[0] == run_id] == []
    assert _notices_of(conn, run_id) == []
    assert _run_state(conn, run_id) == "finished"


def test_a_manual_run_with_the_switch_off_restores_every_held_row(conn, tmp_path):
    """The switch is read whatever the trigger: with `no_route.enabled: false` a manual
    run reopens every posting the rule holds, for an employer still without a route
    too, and reports the rule off."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    held_employer = _employer(conn, "held")
    held = _ended_by_rule(conn, held_employer, anchor, anchor, "Held Role")

    run_id, report = _manual(conn, tmp_path, enabled=False)

    assert report["no_route"]["state"] == "off"
    assert _closed_runs(conn, [held]) == {held: None}
    assert _restored_events(conn) == [
        (run_id, held, held_employer, "rule switched off", None, None)]
    assert [(r["employer_id"], r["why"]) for r in report["no_route"]["restored"]] == [
        (held_employer, "rule switched off")]
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert _notices_of(conn, run_id) == []


def test_t9_a_lost_lock_stops_the_run_before_the_end_step(conn, tmp_path, monkeypatch):
    """An adapter's request finds the run lock taken over: the run stops there, is
    marked failed, and the end step is never reached."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    _routed(conn, "lost", "nrlost", [("Welder", "Cork")], anchor)
    monkeypatch.setitem(run_mod.ADAPTERS, "nrlost", _adapter(
        "nrlost", runlock.LockLost({"owner": "test"}, None)))
    run_id = run_mod.start_run(conn, "schedule", False)

    with pytest.raises(runlock.LockLost):
        run_mod.execute_in(conn, _config(tmp_path), run_id)

    assert _run_state(conn, run_id) == "failed"
    assert conn.execute("SELECT count(*) FROM no_route_event").fetchone()[0] == 0
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert _notices_of(conn, run_id) == []


def test_t9_a_crash_after_the_end_step_leaves_the_endings_committed(conn, tmp_path,
                                                                    monkeypatch):
    """The place tree's rebuild, after the end step, raises: the run is never
    finished, and the endings, their events and the notices stay committed. The
    digest rebuilt for that run carries the ENDED and TO BE ENDED blocks."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})

    def crash(connection):
        raise RuntimeError("place tree broken")

    monkeypatch.setattr(run_mod.placetree_mod, "rebuild", crash)
    run_id = run_mod.start_run(conn, "schedule", False)

    with pytest.raises(RuntimeError, match="place tree broken"):
        run_mod.execute_in(conn, _config(tmp_path), run_id)
    conn.rollback()     # whatever was not committed is gone

    assert _run_state(conn, run_id) == "running"
    assert _closed_run_of(conn, ids["a"]) == {run_id}
    assert _events_of(conn, run_id) == [("ended", posting)
                                        for posting in _postings_of(conn, ids["a"])]
    assert _notices_of(conn, run_id) == [(run_id, ids["w"], anchor, 1)]

    # The recovery is a rebuilt digest of that run (`vedetta digest --run N`): it says
    # what the end step did, from the events and notices it committed.
    lines = render.render_text(rebuild.report_for(conn, _config(tmp_path), run_id)
                               ).splitlines()
    _at(lines, [
        "ENDED, NOT CLOSED: 2 postings of 1 employer with no route to poll",
        FOOTER,
        f"  Employer a: 2 ended - last seen {_day(0)}, last polled {_day(0)} - "
        f"{WHY_ENDED}",
        "  Not in CLOSED SINCE LAST RUN: the employer did not withdraw these; they were",
        "  listed in TO BE ENDED on 28 run days since the last poll.",
        "  To bring them back: give the employer an enabled, verified source, or set",
        "  no_route.enabled: false. The next run restores them.",
        "",
    ], then="SOURCE HEALTH")
    _at(lines, [
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer w: 1 open posting, last polled {_day(0)} - listed on 6 run days "
        "of 28",
        "",
    ], then=FOOTER)


def test_t10_a_route_back_is_reopened_before_its_poll(conn, tmp_path, monkeypatch):
    """The same source enabled again: before its poll the rule's postings are open
    again, so the adapter is handed their keys. The one it serves is re-sighted on its
    own row (no new row, first sighting kept, nothing new); the one it does not serve
    is closed by `close_missing` and counted there, and reported closed again."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employer, postings = _route_back(conn, seen, ended_run)
    adapter = _adapter("nrback", [RawPosting(platform_key="back-0", title="Welder",
                                             location="Cork")])
    monkeypatch.setitem(run_mod.ADAPTERS, "nrback", adapter)
    rows = conn.execute("SELECT count(*) FROM posting").fetchone()[0]

    run_id, report = _scheduled(conn, tmp_path)

    assert adapter.seen == [{"back-0", "back-1"}]
    assert conn.execute("SELECT count(*) FROM posting").fetchone()[0] == rows
    assert [tuple(r) for r in conn.execute(
        "SELECT first_seen_run, last_seen_run FROM posting WHERE id = ?",
        (postings[0],))] == [(seen, run_id)]
    assert report["new"] == [] and report["seeded"] == []
    assert _closed_runs(conn, postings) == {postings[0]: None, postings[1]: run_id}
    assert report["closed"] == 1
    assert _restored_events(conn) == [(run_id, posting, employer, "route back", None,
                                       None) for posting in postings]
    assert report["no_route"]["restored"] == [{
        "employer_id": employer, "display_name": "Employer back", "restored": 2,
        "why": "route back", "posting_ids": postings, "closed_again": 1}]


def _two_route_backs(conn, monkeypatch) -> tuple[dict, dict]:
    """Two employers whose sources are back, each with postings sighted in one run and
    ended by the rule in a later one. `beta` is made first, so that the name order
    (`alpha` before `beta`) is not the order of the ids. `alpha` held three postings
    and its route now serves only the first; `beta` held two and its route serves both.
    Returns ({key: employer_id}, {key: [posting ids]})."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employers, postings = {}, {}
    for key, titles in (("beta", ["Chef", "Baker"]),
                        ("alpha", ["Welder", "Nurse", "Driver"])):
        employer, _source_id, keys = _routed(
            conn, key, f"nr{key}", [(title, "Cork") for title in titles], seen)
        _end_by_rule(conn, ended_run, employer, keys.values())
        employers[key], postings[key] = employer, sorted(keys.values())
    monkeypatch.setitem(run_mod.ADAPTERS, "nralpha", _adapter("nralpha", [
        RawPosting(platform_key="alpha-0", title="Welder", location="Cork")]))
    monkeypatch.setitem(run_mod.ADAPTERS, "nrbeta", _adapter("nrbeta", [
        RawPosting(platform_key="beta-0", title="Chef", location="Cork"),
        RawPosting(platform_key="beta-1", title="Baker", location="Cork")]))
    return employers, postings


def test_t10_every_route_back_of_a_run_is_reported_with_its_own_closed_again(
        conn, tmp_path, monkeypatch):
    """Two employers restored in one run: the report lists both, in name order, each
    with its own count and its own `closed_again` (two of `alpha`'s three postings
    closed again by its poll, none of `beta`'s two)."""
    employers, postings = _two_route_backs(conn, monkeypatch)

    run_id, report = _scheduled(conn, tmp_path)

    assert report["no_route"]["state"] == "acted"
    assert _closed_runs(conn, postings["alpha"] + postings["beta"]) == {
        postings["alpha"][0]: None, postings["alpha"][1]: run_id,
        postings["alpha"][2]: run_id, postings["beta"][0]: None,
        postings["beta"][1]: None}
    assert report["closed"] == 2
    assert report["no_route"]["restored"] == [
        {"employer_id": employers["alpha"], "display_name": "Employer alpha",
         "restored": 3, "why": "route back", "posting_ids": postings["alpha"],
         "closed_again": 2},
        {"employer_id": employers["beta"], "display_name": "Employer beta",
         "restored": 2, "why": "route back", "posting_ids": postings["beta"],
         "closed_again": 0},
    ]


def test_t10_an_erroring_route_back_leaves_every_posting_open(conn, tmp_path,
                                                              monkeypatch):
    """The source is back but erroring: its postings are reopened all the same, and
    nothing closes them on a poll that failed."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employer, postings = _route_back(conn, seen, ended_run)
    conn.execute("UPDATE source SET health = 'error' WHERE employer_id = ?", (employer,))
    conn.commit()
    monkeypatch.setitem(run_mod.ADAPTERS, "nrback",
                        _adapter("nrback", AdapterError("HTTP 503")))

    run_id, report = _scheduled(conn, tmp_path)

    assert [p["outcome"] for p in report["polls"]] == ["error"]
    assert _closed_runs(conn, postings) == {posting: None for posting in postings}
    assert report["closed"] == 0
    assert _events_of(conn, run_id) == [("restored", posting) for posting in postings]


def _still_ended(conn, posting_id: int) -> bool:
    return bool(conn.execute(
        f"SELECT {noroute.ended_clause(conn, 'p')} FROM posting p WHERE p.id = ?",
        (posting_id,)).fetchone()[0])


def test_t11_a_different_route_keeps_a_match_seeds_the_rest_closes_the_others(
        conn, tmp_path, monkeypatch):
    """The employer's old source stays off; a new one on another platform is added.
    Its postings were ended by the rule. The new route serves one with the same title
    and location (kept on its row by rule 2), one unknown (seeded), and one with a
    known title in another place (seeded, tagged as a duplicate). The two it does not
    serve are closed by the ordinary rule, and no repost is paired with a posting the
    rule still holds."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    employer, old_source, keys = _routed(
        conn, "moved", "nrold",
        [("Data Engineer", "Dublin"), ("Nurse", "Cork"), ("Chef", "Rome")], seen)
    conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (old_source,))
    conn.commit()
    _end_by_rule(conn, ended_run, employer, keys.values())
    _routed(conn, "moved-new", "nrnew", employer_id=employer)
    monkeypatch.setitem(run_mod.ADAPTERS, "nrnew", _adapter("nrnew", [
        RawPosting(platform_key="n-1", title="Data Engineer", location="Dublin"),
        RawPosting(platform_key="n-2", title="Welder", location="Galway"),
        RawPosting(platform_key="n-3", title="Chef", location="Milan")]))
    kept, nurse, chef = keys["moved-0"], keys["moved-1"], keys["moved-2"]

    run_id, report = _scheduled(conn, tmp_path)

    assert [tuple(r) for r in conn.execute(
        "SELECT closed_run, last_seen_run FROM posting WHERE id = ?", (kept,))] == [
        (None, run_id)]
    assert report["new"] == []
    assert sorted(p["title"] for p in report["seeded"]) == ["Chef", "Welder"]
    assert conn.execute("SELECT count(*) FROM posting WHERE employer_id = ?",
                        (employer,)).fetchone()[0] == 5
    assert _closed_runs(conn, [nurse, chef]) == {nurse: run_id, chef: run_id}
    assert report["closed"] == 2
    assert [r["previous_id"] for r in insights.reposts(conn)
            if _still_ended(conn, r["previous_id"])] == []


def test_t11_an_employer_whose_rows_were_all_ended_is_not_ended_or_noticed_again(
        conn, tmp_path):
    """Still without a route on the next run: no event row is added for postings
    already ended, the employer is neither ended nor listed again, and it gets no
    notice; the employer still waiting does."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 3)})
    first, report = _scheduled(conn, tmp_path)
    assert [(e["employer_id"], e["count"]) for e in report["no_route"]["ended"]] == [
        (ids["a"], 2)], "precondition: the first run ends the employer"
    events = [tuple(r) for r in conn.execute("SELECT * FROM no_route_event ORDER BY id")]

    second, report = _scheduled(conn, tmp_path)

    assert [tuple(r) for r in conn.execute(
        "SELECT * FROM no_route_event ORDER BY id")] == events
    assert report["no_route"]["ended"] == []
    assert [r["employer_id"] for r in report["no_route"]["pending"]] == [ids["w"]]
    assert _notices_of(conn, second) == [(second, ids["w"], anchor, 1)]
    assert _closed_run_of(conn, ids["a"]) == {first}


@pytest.mark.parametrize("outcome", ["partial", "error"])
def test_t21_a_due_employer_is_ended_whatever_another_route_answered(
        conn, tmp_path, monkeypatch, outcome):
    """No run-wide gate: another employer's source coming back short, or failing,
    does not stop the end step."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})
    _routed(conn, "other", "nrother", [("Welder", "Cork")], anchor)
    answer = (AdapterError("HTTP 503") if outcome == "error" else
              [RawPosting(platform_key="other-0", title="Welder", location="Cork")])
    monkeypatch.setitem(run_mod.ADAPTERS, "nrother",
                        _adapter("nrother", answer, incomplete=True))

    run_id, report = _scheduled(conn, tmp_path)

    assert [p["outcome"] for p in report["polls"]] == [outcome]
    assert report["no_route"]["state"] == "acted"
    assert _closed_run_of(conn, ids["a"]) == {run_id}


def _two_routes(conn, anchor: int, monkeypatch) -> tuple[int, list, dict]:
    """Employer `plain`, polled every run: two postings, of which its adapter serves
    only the first. Employer `back` (see `_route_back`), whose adapter serves an
    empty board. Returns (back employer id, back posting ids, plain {key: id})."""
    back, back_postings = _route_back(conn, anchor, _run(conn, 30))
    _plain, _source_id, plain = _routed(
        conn, "plain", "nrplain", [("Chef", "Rome"), ("Baker", "Rome")], anchor)
    monkeypatch.setitem(run_mod.ADAPTERS, "nrback", _adapter("nrback", []))
    monkeypatch.setitem(run_mod.ADAPTERS, "nrplain", _adapter(
        "nrplain", [RawPosting(platform_key="plain-0", title="Chef", location="Rome")]))
    return back, back_postings, plain


# Three kinds of error, among them a bare Exception, so that a handler narrower than
# `Exception` misses at least one.
RULE_ERRORS = {"sqlite": sqlite3.OperationalError("disk I/O error"),
               "value": ValueError("no anchor"),
               "bare": Exception("unexpected")}


@pytest.mark.parametrize("kind", sorted(RULE_ERRORS))
def test_t22_a_failing_restore_is_undone_and_the_run_polls_and_finishes(
        conn, tmp_path, monkeypatch, kind):
    """The restore step raises after inserting its events and reopening: all of it is
    rolled back, every source is polled, the run finishes and says the rule failed at
    the restore step. The end step does not run: nothing ended, no notice."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    back, back_postings, plain = _two_routes(conn, anchor, monkeypatch)
    ended_run = conn.execute("SELECT closed_run FROM posting WHERE id = ?",
                             (back_postings[0],)).fetchone()[0]
    reopen = noroute._reopen

    def failing(connection, posting_ids):
        reopen(connection, posting_ids)
        raise RULE_ERRORS[kind]

    monkeypatch.setattr(noroute, "_reopen", failing)
    reporter = _Reporter()

    run_id, report = _scheduled(conn, tmp_path, reporter=reporter)

    assert len(report["polls"]) == len(run_mod.verified_sources(conn)) == 2
    assert _run_state(conn, run_id) == "finished"
    assert report["seeding"] is False
    assert report["no_route"] == noroute.failed("restore", RULE_ERRORS[kind], [])
    assert _restored_events(conn) == []
    assert _closed_runs(conn, back_postings) == {p: ended_run for p in back_postings}
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert _events_of(conn, run_id) == [] and _notices_of(conn, run_id) == []
    assert report["closed"] == 1
    assert _no_route_notes(reporter) == ["no-route rule failed at the restore step"]


def test_t22_a_lost_lock_in_the_restore_step_still_stops_the_run(conn, tmp_path,
                                                                 monkeypatch):
    """`runlock.LockLost` is no error of the rule: it passes the handler, and the run
    stops and is marked failed as before."""
    ids, anchor = _waiting(conn, {"a": (2, 28)})

    def lost(connection, run_id, everything):
        raise runlock.LockLost({"owner": "test"}, None)

    monkeypatch.setattr(noroute, "restore", lost)
    run_id = run_mod.start_run(conn, "schedule", False)

    with pytest.raises(runlock.LockLost):
        run_mod.execute_in(conn, _config(tmp_path), run_id)

    assert _run_state(conn, run_id) == "failed"
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert conn.execute("SELECT count(*) FROM no_route_event").fetchone()[0] == 0


@pytest.mark.parametrize("kind", sorted(RULE_ERRORS))
def test_t23_a_failing_end_step_is_undone_and_the_restore_before_it_stays(
        conn, tmp_path, monkeypatch, kind):
    """The end step raises after its endings and notices: both are rolled back, while
    `close_missing`'s closures of the run, and the restore completed before the polls,
    stay. The run finishes and says the rule failed at the end step."""
    ids, anchor = _waiting(conn, {"a": (2, 28), "w": (1, 5)})
    back, back_postings, plain = _two_routes(conn, anchor, monkeypatch)
    write = noroute._write_notices

    def failing(connection, run_id, rows):
        write(connection, run_id, rows)
        raise RULE_ERRORS[kind]

    monkeypatch.setattr(noroute, "_write_notices", failing)
    reporter = _Reporter()

    run_id, report = _scheduled(conn, tmp_path, reporter=reporter)

    assert len(report["polls"]) == 2
    assert _run_state(conn, run_id) == "finished"
    restored = [{"employer_id": back, "display_name": "Employer back", "restored": 2,
                 "why": "route back", "posting_ids": back_postings}]
    assert report["no_route"] == noroute.failed("end", RULE_ERRORS[kind], restored)
    assert _closed_run_of(conn, ids["a"]) == {None}
    assert _notices_of(conn, run_id) == []
    assert _events_of(conn, run_id) == [("restored", p) for p in back_postings]
    assert _closed_runs(conn, back_postings) == {p: None for p in back_postings}
    assert _closed_runs(conn, plain.values()) == {plain["plain-0"]: None,
                                                  plain["plain-1"]: run_id}
    assert report["closed"] == 1
    assert _no_route_notes(reporter) == ["no-route rule failed at the end step"]


@pytest.mark.parametrize("kind", sorted(RULE_ERRORS))
def test_t23_a_failing_end_step_reports_every_restore_before_it(
        conn, tmp_path, monkeypatch, kind):
    """Two employers restored before the polls, then the end step raises: the failed
    report carries both restored rows, in name order, with `closed_again` unknown, and
    both restores stay in the database."""
    employers, postings = _two_route_backs(conn, monkeypatch)
    write = noroute._write_notices

    def failing(connection, run_id, rows):
        write(connection, run_id, rows)
        raise RULE_ERRORS[kind]

    monkeypatch.setattr(noroute, "_write_notices", failing)

    run_id, report = _scheduled(conn, tmp_path)

    assert _run_state(conn, run_id) == "finished"
    assert report["no_route"] == noroute.failed("end", RULE_ERRORS[kind], [
        {"employer_id": employers["alpha"], "display_name": "Employer alpha",
         "restored": 3, "why": "route back", "posting_ids": postings["alpha"]},
        {"employer_id": employers["beta"], "display_name": "Employer beta",
         "restored": 2, "why": "route back", "posting_ids": postings["beta"]},
    ])
    assert [row["closed_again"] for row in report["no_route"]["restored"]] == [
        None, None]
    assert _restored_events(conn) == sorted(
        [(run_id, posting, employers[key], "route back", None, None)
         for key in ("alpha", "beta") for posting in postings[key]],
        key=lambda event: event[1])
    assert _closed_runs(conn, postings["alpha"] + postings["beta"]) == {
        postings["alpha"][0]: None, postings["alpha"][1]: run_id,
        postings["alpha"][2]: run_id, postings["beta"][0]: None,
        postings["beta"][1]: None}


def test_t23_a_lost_lock_in_the_end_step_still_stops_the_run(conn, tmp_path,
                                                             monkeypatch):
    """`runlock.LockLost` raised by the end step passes its handler too: the run
    stops and is marked failed."""
    _waiting(conn, {"a": (2, 28)})

    def lost(connection, run_id, restored, act, defer):
        raise runlock.LockLost({"owner": "test"}, None)

    monkeypatch.setattr(noroute, "close_out", lost)
    run_id = run_mod.start_run(conn, "schedule", False)

    with pytest.raises(runlock.LockLost):
        run_mod.execute_in(conn, _config(tmp_path), run_id)

    assert _run_state(conn, run_id) == "failed"


# --- T13: the digest says what the rule did -------------------------------------------
#
# Whole lines, compared exactly. A block is checked from its heading to the blank line
# that ends it, and then the heading that follows it, so a line left out, a line added,
# a missing blank line and a block out of place all fail.

FOOTER = "-" * 62


def _digest(no_route: dict | None = None, closed: int = 0, unwatched=(),
            polls=()) -> dict:
    """A run report as the digest reads it; `no_route` left out when None."""
    report = {"run_id": 9, "seeding": False, "polls": list(polls), "new": [],
              "seeded": [], "excluded": [], "excluded_reasons": {}, "closed": closed,
              "sources": 1, "unwatched": list(unwatched)}
    if no_route is not None:
        report["no_route"] = no_route
    return report


def _rule(**changes) -> dict:
    """`report["no_route"]` of an `acted` run that did nothing, with `changes`."""
    values = {"state": "acted", "ended": [], "restored": [], "pending": [],
              "held_total": 0, "without_route": 10, "limit": 750, "wait_days": 28,
              "failed_step": None, "error": None}
    assert set(changes) <= set(values)
    values.update(changes)
    assert tuple(values) == noroute.REPORT_KEYS
    return values


def _ended_row(key: str, count: int, last_seen: str | None = _day(0),
               last_polled: str | None = _day(0), triaged=()) -> dict:
    row = {"employer_id": 1, "display_name": f"Employer {key}", "count": count,
           "last_seen": last_seen, "last_polled": last_polled, "why": WHY_ENDED,
           "triaged": [{"title": t, "state": s} for t, s in triaged]}
    assert tuple(row) == noroute.ENDED_KEYS
    return row


def _restored_row(key: str, count: int, closed_again: int | None,
                  why: str = "route back") -> dict:
    row = {"employer_id": 1, "display_name": f"Employer {key}", "restored": count,
           "why": why, "posting_ids": list(range(1, count + 1))}
    assert tuple(row) == noroute.RESTORED_KEYS
    return {**row, "closed_again": closed_again}


def _lines(report: dict) -> list[str]:
    return render.render_text(report).splitlines()


def _at(lines: list[str], expected: list[str], then: str) -> None:
    """`expected` occurs once in `lines`, starting at its first line, and the line
    right after it is `then`."""
    assert lines.count(expected[0]) == 1, (expected[0], lines)
    i = lines.index(expected[0])
    assert lines[i:i + len(expected) + 1] == [*expected, then], lines


def test_t13_a_report_without_the_rule_or_with_nothing_to_say_renders_as_before():
    """An older report (no `no_route` key), one whose rule is off, and an `acted` run
    that ended, restored and listed nothing all give the same mail."""
    before = _digest(closed=2)
    off = _digest(_rule(state="off", without_route=None), closed=2)
    quiet = _digest(_rule(), closed=2)
    # The first line carries the minute the digest was rendered.
    assert _lines(off)[1:] == _lines(before)[1:]
    assert _lines(quiet)[1:] == _lines(before)[1:]
    assert render.subject(off) == render.subject(quiet) == render.subject(before) == (
        "Vedetta: nothing new")
    for heading in ("NO-ROUTE", "ENDED", "RESTORED", "HELD", "TO BE ENDED"):
        assert not any(heading in line for line in _lines(quiet))


def test_t13_a_failed_restore_step_says_the_rule_did_nothing():
    report = _digest(_rule(state="failed", without_route=None, failed_step="restore",
                           error="RuntimeError: the restore broke"))
    _at(_lines(report), [
        "NO-ROUTE RULE FAILED in this run, at the restore step: RuntimeError: the "
        "restore broke",
        "  The rule ended nothing and restored nothing in this run.",
        "  Every source was polled as usual. The next run tries again.",
        "",
    ], then="SOURCE HEALTH")
    assert render.subject(report) == "Vedetta: nothing new, no-route rule failed"


def test_t13_a_failed_end_step_says_the_restore_before_it_stays():
    report = _digest(_rule(state="failed", without_route=None, failed_step="end",
                           error="ValueError: the end step broke",
                           restored=[_restored_row("r", 2, None)]),
                     closed=4)
    lines = _lines(report)
    _at(lines, ["CLOSED SINCE LAST RUN: 4", ""],
        then="NO-ROUTE RULE FAILED in this run, at the end step: ValueError: the end "
             "step broke")
    _at(lines, [
        "NO-ROUTE RULE FAILED in this run, at the end step: ValueError: the end step "
        "broke",
        "  The rule ended nothing in this run. The restore before the",
        "  polls had completed and stays (RESTORED below).",
        "  Every source was polled as usual. The next run tries again.",
        "",
        "RESTORED: 2 postings of 1 employer, no longer ended by the no-route rule",
        "  Employer r: 2 restored - route back",
        "",
    ], then="SOURCE HEALTH")
    assert render.subject(report) == (
        "Vedetta: nothing new, 2 restored, no-route rule failed")


def test_t13_a_failed_end_step_with_no_restore_before_it():
    report = _digest(_rule(state="failed", without_route=None, failed_step="end",
                           error="ValueError: the end step broke"))
    _at(_lines(report), [
        "NO-ROUTE RULE FAILED in this run, at the end step: ValueError: the end step "
        "broke",
        "  The rule ended nothing in this run.",
        "  Every source was polled as usual. The next run tries again.",
        "",
    ], then="SOURCE HEALTH")


def test_t13_ended_restored_and_to_be_ended_blocks_line_by_line():
    """An `acted` run that ended two employers, restored two and still lists two:
    ENDED and RESTORED after CLOSED SINCE LAST RUN, whose count is close_missing's
    alone; TO BE ENDED after NOT WATCHED, with "1 run day" for the first listing."""
    rule = _rule(
        ended=[_ended_row("a", 2, last_seen=_day(2),
                          triaged=[("Platform engineer", "applied"),
                                   ("Site reliability engineer", "interview")]),
               _ended_row("b", 1, last_polled=None)],
        restored=[_restored_row("c", 2, 1), _restored_row("d", 1, 0)],
        pending=[_report_pending(5, "w", 4, 6, False),
                 _report_pending(6, "x", 1, 1, False, last_polled=_day(3))])
    report = _digest(rule, closed=3, unwatched=[{"display_name": "Employer w"}])
    lines = _lines(report)
    _at(lines, [
        "CLOSED SINCE LAST RUN: 3",
        "",
        "ENDED, NOT CLOSED: 3 postings of 2 employers with no route to poll",
        "-" * 62,
        f"  Employer a: 2 ended - last seen {_day(2)}, last polled {_day(0)} - "
        f"{WHY_ENDED}",
        "      triaged: Platform engineer (applied)",
        "      triaged: Site reliability engineer (interview)",
        f"  Employer b: 1 ended - last seen {_day(0)}, last polled never - {WHY_ENDED}",
        "  Not in CLOSED SINCE LAST RUN: the employer did not withdraw these; they were",
        "  listed in TO BE ENDED on 28 run days since the last poll.",
        "  To bring them back: give the employer an enabled, verified source, or set",
        "  no_route.enabled: false. The next run restores them.",
        "",
        "RESTORED: 3 postings of 2 employers, no longer ended by the no-route rule",
        "  Employer c: 2 restored - route back; 1 closed again by this run's poll",
        "  Employer d: 1 restored - route back; 0 closed again by this run's poll",
        "",
    ], then="SOURCE HEALTH")
    _at(lines, [
        "  (listed so the gap is visible; absence here would look like silence)",
        "",
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer w: 4 open postings, last polled {_day(0)} - listed on 6 run days "
        "of 28",
        f"  Employer x: 1 open posting, last polled {_day(3)} - listed on 1 run day of 28",
        "",
    ], then=FOOTER)
    assert not any(line.startswith(("HELD", "NO-ROUTE")) for line in lines)
    assert render.subject(report) == (
        "Vedetta: nothing new, 3 ended (no route), 3 restored")


def test_t13_a_pending_employer_never_polled_reads_last_polled_never():
    """An employer none of whose sources was ever polled has no last poll: its TO BE
    ENDED line says "never", not None."""
    row = {**_report_pending(5, "x", 2, 3, False), "last_polled": None}
    lines = _lines(_digest(_rule(pending=[row])))
    _at(lines, ["TO BE ENDED - no route to poll; ended after 28 run days of notice:",
                "  Employer x: 2 open postings, last polled never - listed on 3 run "
                "days of 28",
                ""], then=FOOTER)


def test_t13_one_posting_of_one_employer_is_singular():
    rule = _rule(ended=[_ended_row("a", 1)],
                 restored=[_restored_row("c", 1, None, why="rule switched off")])
    lines = _lines(_digest(rule))
    _at(lines, ["ENDED, NOT CLOSED: 1 posting of 1 employer with no route to poll",
                "-" * 62], then=f"  Employer a: 1 ended - last seen {_day(0)}, last "
                                f"polled {_day(0)} - {WHY_ENDED}")
    _at(lines, ["RESTORED: 1 posting of 1 employer, no longer ended by the no-route "
                "rule",
                "  Employer c: 1 restored - rule switched off",
                ""], then="SOURCE HEALTH")


def test_t13_the_constants_are_read_from_the_report():
    """The wait and the limit printed are the report's, not the module's."""
    rule = _rule(state="held", wait_days=7, limit=5, held_total=6, without_route=6,
                 pending=[_report_pending(5, "a", 6, 7, True)])
    lines = _lines(_digest(rule))
    assert ("HELD: 6 postings due to be ended, more than the limit of 5 - nothing "
            "ended") in lines
    _at(lines, ["TO BE ENDED - no route to poll; ended after 7 run days of notice:",
                f"  Employer a: 6 open postings, last polled {_day(0)} - listed on 7 run "
                "days of 7",
                ""], then=FOOTER)
    rule = _rule(ended=[_ended_row("a", 1)], wait_days=7)
    assert "  listed in TO BE ENDED on 7 run days since the last poll." in _lines(
        _digest(rule))


def test_t13_a_held_run_lists_the_due_employers_and_reads_28_of_28(conn, monkeypatch):
    """The held run of T8, rendered: HELD names the two due employers, RESTORED comes
    before it, and TO BE ENDED lists all three, the due ones at "28 run days of 28"
    although they were listed on 28 and 30 dates before this run."""
    monkeypatch.setattr(noroute, "LIMIT", 5)
    _waiting(conn, {"a": (3, 28), "b": (3, 30), "w": (2, 5)})
    this_run = _run(conn, 40, state="running")
    rule = _close(conn, this_run, restored=[{
        "employer_id": 99, "display_name": "Employer r", "restored": 1,
        "why": "route back", "posting_ids": []}])
    assert rule["state"] == "held"

    report = _digest(rule)
    lines = _lines(report)
    _at(lines, [
        "RESTORED: 1 posting of 1 employer, no longer ended by the no-route rule",
        "  Employer r: 1 restored - route back; 0 closed again by this run's poll",
        "",
        "HELD: 6 postings due to be ended, more than the limit of 5 - nothing ended",
        "  Employer a: 3 due",
        "  Employer b: 3 due",
        "  The limit is a constant (vedetta/noroute.py). A watchlist that lost its",
        "  verified_on values looks exactly like this.",
        "",
    ], then="SOURCE HEALTH")
    _at(lines, [
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer a: 3 open postings, last polled {_day(0)} - listed on 28 run days "
        "of 28",
        f"  Employer b: 3 open postings, last polled {_day(0)} - listed on 28 run days "
        "of 28",
        f"  Employer w: 2 open postings, last polled {_day(0)} - listed on 6 run days "
        "of 28",
        "",
    ], then=FOOTER)
    assert not any(line.startswith("ENDED") for line in lines)
    assert render.subject(report) == (
        "Vedetta: nothing new, 1 restored, no-route limit: nothing ended, "
        "8 postings without a route")


def test_t13_the_first_listing_reads_1_run_day_of_28(conn):
    """An employer never listed before, in its first scheduled run on the new code."""
    _waiting(conn, {"n": (1, 0)})
    this_run = _run(conn, 1, state="running")
    rule = _close(conn, this_run)
    assert rule["state"] == "acted"
    _at(_lines(_digest(rule)), [
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer n: 1 open posting, last polled {_day(0)} - listed on 1 run day of 28",
        "",
    ], then=FOOTER)


def test_t13_closed_since_last_run_counts_close_missing_alone():
    """3 closed by close_missing and 5 ended by the rule: CLOSED says 3; with none
    closed by close_missing there is no CLOSED line at all."""
    rule = _rule(ended=[_ended_row("a", 5)])
    assert "CLOSED SINCE LAST RUN: 3" in _lines(_digest(rule, closed=3))
    lines = _lines(_digest(rule, closed=0))
    assert not any(line.startswith("CLOSED") for line in lines)
    assert "ENDED, NOT CLOSED: 5 postings of 1 employer with no route to poll" in lines


@pytest.mark.parametrize("without_route, limit, shown", [
    (751, 750, True), (750, 750, False), (None, 750, False), (6, 5, True),
    (5, 5, False)])
def test_t13_the_day_one_bit_shows_only_above_the_limit(without_route, limit, shown):
    report = _digest(_rule(without_route=without_route, limit=limit))
    bit = f", {without_route} postings without a route"
    assert render.subject(report) == "Vedetta: nothing new" + (bit if shown else "")


def test_t13_the_subject_bits_follow_the_source_bits_in_their_order():
    polls = [{"outcome": "error", "source_id": 1}]
    acted = _rule(ended=[_ended_row("a", 2), _ended_row("b", 1)],
                  restored=[_restored_row("c", 2, 0), _restored_row("d", 2, 1)],
                  without_route=751)
    assert render.subject(_digest(acted, polls=polls)) == (
        "Vedetta: nothing new, 1 source failing, 3 ended (no route), 4 restored, "
        "751 postings without a route")
    held = _rule(state="held", held_total=800, without_route=900,
                 restored=[_restored_row("c", 1, 0)])
    assert render.subject(_digest(held)) == (
        "Vedetta: nothing new, 1 restored, no-route limit: nothing ended, "
        "900 postings without a route")


def test_t13_a_subject_with_one_posting_ended_carries_the_ended_bit():
    report = _digest(_rule(ended=[_ended_row("a", 1)], without_route=None))
    assert render.subject(report) == "Vedetta: nothing new, 1 ended (no route)"


@pytest.mark.parametrize("state", ["deferred", "not_scheduled"])
def test_t13_to_be_ended_is_listed_in_a_run_that_ends_nothing(state):
    """A run whose digest is not mailed, and a run that is not scheduled, end nothing;
    the employers still waiting are listed all the same."""
    rule = _rule(state=state, pending=[_report_pending(5, "w", 2, 4, False)])
    _at(_lines(_digest(rule)), [
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer w: 2 open postings, last polled {_day(0)} - listed on 4 run days "
        "of 28",
        "",
    ], then=FOOTER)


def test_t13_with_the_switch_off_restored_is_listed_with_its_why():
    rule = _rule(state="off", without_route=None,
                 restored=[_restored_row("c", 2, 0, why="rule switched off")])
    report = _digest(rule)
    _at(_lines(report), [
        "RESTORED: 2 postings of 1 employer, no longer ended by the no-route rule",
        "  Employer c: 2 restored - rule switched off; 0 closed again by this run's "
        "poll",
        "",
    ], then="SOURCE HEALTH")
    assert render.subject(report) == "Vedetta: nothing new, 2 restored"


# --- the rebuilt digest: noroute.for_run ----------------------------------------------
#
# A rebuilt digest (`vedetta digest --run N`) reads what the rule did in run N back from
# that run's events and notices: the same ENDED, RESTORED, HELD and TO BE ENDED blocks
# as the run's own digest, after the postings have been restored and the route has
# come back since.

def _rebuilt(conn, tmp_path, run_id: int) -> dict:
    return rebuild.report_for(conn, _config(tmp_path), run_id)


def _block(lines: list[str], heading: str) -> list[str]:
    """The block of `lines` whose first line starts with `heading`, up to and with its
    blank line."""
    starts = [i for i, line in enumerate(lines) if line.startswith(heading)]
    assert len(starts) == 1, (heading, lines)
    end = lines.index("", starts[0])
    return lines[starts[0]:end + 1]


def _ending_then_back(conn, tmp_path, monkeypatch):
    """Three employers, each polled for the last time in one run on DAY0 (the anchor)
    and then switched off: `b` (made first, so that the name order is not the id
    order) and `a`, listed on 28 dates since, and `w`, listed on 5. `b` holds Chef and
    Baker, both triaged, and a triaged posting closed by the ordinary rule before.
    The first scheduled run ends `a` and `b` and lists `w` with its 2 open postings.
    Then all three routes come back, and the second run restores `a` and `b`: `a`'s
    route serves only Welder (Nurse is closed again), `b`'s serves both of its
    postings, `w`'s only Driver (Cook is closed, so `w` holds 1 open posting now).
    Returns ({key: employer_id}, first run, its report, second run, its report)."""
    _other_postings(conn, _run(conn, 0, hour=3))
    anchor = _run(conn, 0)
    ids, served = {}, {}
    for key, titles in (("b", ["Chef", "Baker", "Closed"]), ("a", ["Welder", "Nurse"]),
                        ("w", ["Driver", "Cook"])):
        employer, source, keys = _routed(
            conn, key, f"nr{key}", [(title, "Cork") for title in titles], anchor)
        _poll(conn, anchor, source)
        conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (source,))
        conn.commit()
        ids[key] = employer
        served[key] = [RawPosting(platform_key=k, title=t, location="Cork")
                       for k, t in zip(keys, titles)]
    closed = _postings_of(conn, ids["b"])[2]
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (anchor, closed))
    for posting, stage in ((_postings_of(conn, ids["b"])[0], "interviewing"),
                           (_postings_of(conn, ids["b"])[1], "applied"),
                           (closed, "rejected")):
        conn.execute("INSERT INTO triage (posting_id, state, decided_at) VALUES (?,?,?)",
                     (posting, stage, "2026-09-02T09:00:00Z"))
    conn.commit()
    for day in range(1, 29):
        run_id = _run(conn, day)
        for key in ("a", "b") if day > 5 else ("a", "b", "w"):
            _notice(conn, run_id, ids[key], anchor)

    first, first_report = _scheduled(conn, tmp_path)
    assert first_report["no_route"]["state"] == "acted"
    assert [r["employer_id"] for r in first_report["no_route"]["ended"]] == [
        ids["a"], ids["b"]]

    conn.execute("UPDATE source SET enabled = 1")
    conn.commit()
    for key, items in (("a", served["a"][:1]), ("b", served["b"][:2]),
                       ("w", served["w"][:1])):
        monkeypatch.setitem(run_mod.ADAPTERS, f"nr{key}", _adapter(f"nr{key}", items))
    second, second_report = _scheduled(conn, tmp_path)
    assert [(r["employer_id"], r["closed_again"])
            for r in second_report["no_route"]["restored"]] == [(ids["a"], 1),
                                                                (ids["b"], 0)]
    return ids, first, first_report, second, second_report


def test_t14_a_rebuilt_digest_of_the_ending_run_carries_the_same_ended_block(
        conn, tmp_path, monkeypatch):
    """After the postings were restored and re-sighted by the route that came back,
    the digest rebuilt for the ending run says what that run's own digest said: the
    same `ended` rows (each employer's last sighting and last poll as they stood then,
    the triaged postings it ended in id order and not the one closed before) and the
    same ENDED block, and no RESTORED block."""
    ids, first, live, _second, _later = _ending_then_back(conn, tmp_path, monkeypatch)

    report = _rebuilt(conn, tmp_path, first)

    assert report["no_route"] == {**live["no_route"], "state": "rebuilt",
                                  "without_route": None}
    lines = render.render_text(report).splitlines()
    assert _block(lines, "ENDED, NOT CLOSED") == [
        "ENDED, NOT CLOSED: 4 postings of 2 employers with no route to poll",
        FOOTER,
        f"  Employer a: 2 ended - last seen {_day(0)}, last polled {_day(0)} - "
        f"{WHY_ENDED}",
        f"  Employer b: 2 ended - last seen {_day(0)}, last polled {_day(0)} - "
        f"{WHY_ENDED}",
        "      triaged: Chef (interviewing)",
        "      triaged: Baker (applied)",
        "  Not in CLOSED SINCE LAST RUN: the employer did not withdraw these; they were",
        "  listed in TO BE ENDED on 28 run days since the last poll.",
        "  To bring them back: give the employer an enabled, verified source, or set",
        "  no_route.enabled: false. The next run restores them.",
        "",
    ]
    assert _block(lines, "ENDED, NOT CLOSED") == _block(
        render.render_text(live).splitlines(), "ENDED, NOT CLOSED")
    assert not any(line.startswith(("RESTORED", "HELD")) for line in lines)
    assert "4 ended (no route)" in render.subject(report)


def test_t14_a_rebuilt_pending_run_shows_the_same_d_of_28_after_the_route_came_back(
        conn, tmp_path, monkeypatch):
    """`w`'s route came back and was polled in the second run, which moved its anchor
    past every notice and closed one of its two postings. The digest rebuilt for the
    first run still lists it as that run's own digest did: 2 open postings (the count
    on its notice, not the one open now), "listed on 6 run days of 28", last polled
    on DAY0."""
    ids, first, live, _second, _later = _ending_then_back(conn, tmp_path, monkeypatch)
    assert noroute._anchor(conn, ids["w"]) > first
    assert conn.execute("SELECT count(*) FROM posting WHERE employer_id = ?"
                        " AND closed_run IS NULL", (ids["w"],)).fetchone()[0] == 1

    report = _rebuilt(conn, tmp_path, first)

    assert report["no_route"]["pending"] == [
        _report_pending(ids["w"], "w", 2, 6, False)]
    block = _block(render.render_text(report).splitlines(), "TO BE ENDED")
    assert block == [
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer w: 2 open postings, last polled {_day(0)} - listed on 6 run days "
        "of 28",
        "",
    ]
    assert block == _block(render.render_text(live).splitlines(), "TO BE ENDED")


def test_t14_a_rebuilt_digest_of_the_restoring_run_carries_its_restored_block(
        conn, tmp_path, monkeypatch):
    """The second run restored `a` and `b`: its rebuilt digest has the same restored
    rows, each with its own `closed_again`, the same RESTORED block, and neither ENDED
    nor TO BE ENDED."""
    _ids, _first, _earlier, second, live = _ending_then_back(conn, tmp_path, monkeypatch)

    report = _rebuilt(conn, tmp_path, second)

    assert report["no_route"] == {**live["no_route"], "state": "rebuilt",
                                  "without_route": None}
    lines = render.render_text(report).splitlines()
    assert _block(lines, "RESTORED") == [
        "RESTORED: 4 postings of 2 employers, no longer ended by the no-route rule",
        "  Employer a: 2 restored - route back; 1 closed again by this run's poll",
        "  Employer b: 2 restored - route back; 0 closed again by this run's poll",
        "",
    ]
    assert _block(lines, "RESTORED") == _block(render.render_text(live).splitlines(),
                                                "RESTORED")
    assert not any(line.startswith(("ENDED", "HELD", "TO BE ENDED")) for line in lines)


def test_for_run_of_a_held_run_is_held(conn, monkeypatch):
    """The held run of T8, read back once finished: the due employers it listed make
    it `held`, with the same rows and total as the run's own answer, and its HELD
    block."""
    monkeypatch.setattr(noroute, "LIMIT", 5)
    _waiting(conn, {"a": (3, 28), "b": (3, 30), "w": (2, 5)})
    this_run = _run(conn, 40, state="running")
    live = _close(conn, this_run)
    assert live["state"] == "held"
    _finish(conn, this_run)

    answer = noroute.for_run(conn, this_run)

    assert tuple(answer) == noroute.REPORT_KEYS
    assert answer == {**live, "without_route": None}
    assert [(r["d"], r["due"]) for r in answer["pending"]] == [
        (28, True), (28, True), (6, False)]
    assert answer["held_total"] == 6
    assert _block(_lines(_digest(answer)), "HELD") == _block(_lines(_digest(live)),
                                                             "HELD")


def test_for_run_counts_a_date_already_noticed_that_day_once(conn):
    """Three scheduled runs on one new date after 3 noticed dates: each read back shows
    "listed on 4 run days", as each showed when it ran: the later two find their date
    already counted."""
    ids, _anchor = _waiting(conn, {"a": (2, 3)})
    lives = []
    for hour in (5, 11, 17):
        run_id = _run(conn, 4, hour=hour, state="running")
        lives.append((run_id, _close(conn, run_id)))
        _finish(conn, run_id)

    for run_id, live in lives:
        answer = noroute.for_run(conn, run_id)
        assert answer == {**live, "state": "rebuilt", "without_route": None}
        assert [(r["employer_id"], r["d"]) for r in answer["pending"]] == [(ids["a"], 4)]


def test_for_run_counts_a_date_already_noticed_from_its_own_anchor_after_a_later_poll(
        conn):
    """Two scheduled runs on one new date after 3 noticed dates, then a poll of the
    employer's source in a later run, which moves its anchor past every notice. The
    second run, read back, still finds its date already counted from the anchor on its
    own notice: "listed on 4 run days", as it showed when it ran, not 5."""
    ids, anchor = _waiting(conn, {"a": (1, 3), "b": (1, 3)})
    lives = []
    for hour in (5, 11):
        run_id = _run(conn, 4, hour=hour, state="running")
        lives.append((run_id, _close(conn, run_id)))
        _finish(conn, run_id)
    later = _run(conn, 5)
    for employer in ids.values():
        source = conn.execute("SELECT id FROM source WHERE employer_id = ?",
                              (employer,)).fetchone()[0]
        _poll(conn, later, source)
    second, live = lives[1]
    assert noroute._anchor(conn, ids["a"]) == later > second > anchor

    answer = noroute.for_run(conn, second)

    assert answer == {**live, "state": "rebuilt", "without_route": None}
    assert [(r["employer_id"], r["d"], r["due"]) for r in answer["pending"]] == [
        (ids["a"], 4, False), (ids["b"], 4, False)]


def test_for_run_of_a_run_that_listed_27_dates_on_a_new_date_is_not_held(conn):
    """27 noticed dates behind a scheduled run on a new date: the run listed the
    employer as "28 of 28" and did not end it (27 is not due). Read back, the row has
    d 28 and due False, the state is `rebuilt`, not `held`, and the digest has no HELD
    block."""
    ids, _anchor = _waiting(conn, {"a": (2, 27), "w": (1, 5)})
    this_run = _run(conn, 28, state="running")
    live = _close(conn, this_run)
    assert live["state"] == "acted" and live["ended"] == []
    _finish(conn, this_run)

    answer = noroute.for_run(conn, this_run)

    assert answer == {**live, "state": "rebuilt", "without_route": None}
    assert [(r["employer_id"], r["d"], r["due"]) for r in answer["pending"]] == [
        (ids["a"], 28, False), (ids["w"], 6, False)]
    assert answer["held_total"] == 0
    lines = _lines(_digest(answer))
    assert not any(line.startswith("HELD") for line in lines)
    assert _block(lines, "TO BE ENDED") == [
        "TO BE ENDED - no route to poll; ended after 28 run days of notice:",
        f"  Employer a: 2 open postings, last polled {_day(0)} - listed on 28 run days "
        "of 28",
        f"  Employer w: 1 open posting, last polled {_day(0)} - listed on 6 run days "
        "of 28",
        "",
    ]


def test_for_run_of_a_posting_seen_by_no_run_up_to_its_ending_reads_last_seen_none(
        conn, tmp_path):
    """A posting older than the sighting rows, ended by the rule, then seen again by a
    later run, which moved its `last_seen_run` past the ending: no sighting and no
    `last_seen_run` at or before the ending run. Read back, its `last_seen` is None
    and the rebuilt digest says "last seen never"; the other ended employer keeps its
    date."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    unseen = _employer(conn, "u")
    dated = _employer(conn, "v")
    resighted = _ended_by_rule(conn, unseen, seen, ended_run, "Chef")
    _ended_by_rule(conn, dated, seen, ended_run, "Baker")
    later = _run(conn, 31)
    source = _source(conn, unseen)
    conn.execute(
        """INSERT INTO sighting (run_id, source_id, posting_id, platform_key,
                                 content_hash) VALUES (?,?,?,?,?)""",
        (later, source, resighted, "u-0", "0" * 32))
    conn.execute("UPDATE posting SET last_seen_run = ? WHERE id = ?", (later, resighted))
    conn.commit()

    answer = noroute.for_run(conn, ended_run)

    assert [(r["employer_id"], r["last_seen"]) for r in answer["ended"]] == [
        (unseen, None), (dated, _day(0))]
    lines = render.render_text(_rebuilt(conn, tmp_path, ended_run)).splitlines()
    assert f"  Employer u: 1 ended - last seen never, last polled never - {WHY_ENDED}" \
        in lines
    assert f"  Employer v: 1 ended - last seen {_day(0)}, last polled never - " \
        f"{WHY_ENDED}" in lines


def test_for_run_of_employers_never_polled_reads_last_polled_none(conn):
    """Two employers none of whose sources was ever polled: one ended, one listed.
    Read back, both have `last_polled` None, as the run's own answer had, and the
    ended one keeps the date of the last run that saw its postings."""
    seen = _run(conn, 0)
    ended = _employer(conn, "e")
    listed = _employer(conn, "l")
    for employer in (ended, listed):
        _posting(conn, employer, seen)
    for day in range(1, 29):
        run_id = _run(conn, day)
        _notice(conn, run_id, ended, seen)
        if day <= 2:
            _notice(conn, run_id, listed, seen)
    this_run = _run(conn, 40, state="running")
    live = _close(conn, this_run)
    _finish(conn, this_run)

    answer = noroute.for_run(conn, this_run)

    assert answer == {**live, "state": "rebuilt", "without_route": None}
    assert [(r["employer_id"], r["last_seen"], r["last_polled"])
            for r in answer["ended"]] == [(ended, _day(0), None)]
    assert [(r["employer_id"], r["last_polled"], r["d"]) for r in answer["pending"]] == [
        (listed, None, 3)]


def test_for_run_of_a_notice_with_a_poll_in_its_own_run_reads_that_runs_date(conn):
    """The employer's source is polled in a run and then switched off (a configuration
    sync while the run is still going), so the end step of that same run lists it with
    d = 1, last polled on that run's date. Read back, the pending row keeps that date:
    the poll of the run itself counts."""
    employer = _employer(conn, "a")
    source = _source(conn, employer)
    first = _run(conn, 0)
    _poll(conn, first, source)
    _posting(conn, employer, first)
    this_run = _run(conn, 5, state="running")
    _poll(conn, this_run, source)
    conn.execute("UPDATE source SET enabled = 0 WHERE id = ?", (source,))
    conn.commit()
    live = _close(conn, this_run)
    assert live["pending"] == [_report_pending(employer, "a", 1, 1, False,
                                               last_polled=_day(5))]
    _finish(conn, this_run)

    answer = noroute.for_run(conn, this_run)

    assert [(r["employer_id"], r["last_polled"], r["d"]) for r in answer["pending"]] == [
        (employer, _day(5), 1)]
    assert answer["pending"] == live["pending"]


def test_for_run_of_a_run_that_ended_listed_and_restored_nothing(conn):
    """A run with no event and no notice of its own, beside runs that have both: the
    shape of the answer, with empty lists."""
    _waiting(conn, {"a": (1, 28), "w": (1, 3)})
    acting = _run(conn, 40, state="running")
    _close(conn, acting)
    _finish(conn, acting)
    quiet = _run(conn, 41)

    assert noroute.for_run(conn, quiet) == {
        "state": "rebuilt", "ended": [], "restored": [], "pending": [], "held_total": 0,
        "without_route": None, "limit": 750, "wait_days": 28, "failed_step": None,
        "error": None}


@pytest.mark.parametrize("dropped", [("no_route_event", "no_route_notice"),
                                     ("no_route_event",), ("no_route_notice",)])
def test_for_run_without_the_tables_answers_the_empty_shape(tmp_path, dropped):
    """A database without the rule's tables, or without one of them, read read-only:
    no error, and the shape with empty lists."""
    path = tmp_path / "old.db"
    writer = db.connect(path)
    run_id = _run(writer, 0)
    for table in dropped:
        writer.execute(f"DROP TABLE {table}")
    writer.commit()
    writer.close()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        answer = noroute.for_run(conn, run_id)
    finally:
        conn.close()
    assert answer == {
        "state": "rebuilt", "ended": [], "restored": [], "pending": [], "held_total": 0,
        "without_route": None, "limit": 750, "wait_days": 28, "failed_step": None,
        "error": None}


def test_for_run_of_a_run_with_the_switch_off_reads_back_why_it_restored(conn):
    """A run with the switch off restored every held row, of two employers: read back,
    the restored rows say "rule switched off", as the run's own answer did, and
    nothing is listed."""
    seen = _run(conn, 0)
    ended_run = _run(conn, 30)
    for key in ("y", "x"):
        employer = _employer(conn, key)
        for title in ("Chef", "Baker"):
            _ended_by_rule(conn, employer, seen, ended_run, title)
    this_run = _run(conn, 31, state="running")
    restored = noroute.restore(conn, this_run, everything=True)
    live = _close(conn, this_run, restored=restored, act=False)
    _finish(conn, this_run)

    answer = noroute.for_run(conn, this_run)

    assert answer == {**live, "state": "rebuilt"}
    assert [(r["display_name"], r["restored"], r["why"]) for r in answer["restored"]] == [
        ("Employer x", 2, "rule switched off"), ("Employer y", 2, "rule switched off")]


# --- T18: the agent interface -------------------------------------------------

ALL_POSTINGS = {"scope": "all", "state": "all"}


def _db_path(conn) -> str:
    return conn.execute("PRAGMA database_list").fetchone()[2]


def _api_database(conn):
    """Two employers with no route, each holding open postings; two batches of ended
    postings (one per employer, in two runs); one posting closed by the ordinary rule;
    one open posting of an employer that is polled. Returns the ids the tests name."""
    a, _sa, anchor_a = _switched_off_employer(conn, key="a", postings=2)
    b, _sb, anchor_b = _switched_off_employer(conn, key="b", postings=3)
    live = _employer(conn, "live")
    live_source = _source(conn, live)
    first = _run(conn, 30)
    second = _run(conn, 31)
    _poll(conn, first, live_source)
    _noticed_dates(conn, a, anchor_a, range(1, 4))
    ended_a = _ended_by_rule(conn, a, anchor_a, first, "ended a")
    ended_b = _ended_by_rule(conn, b, anchor_b, second, "ended b")
    ordinary = _posting(conn, live, first, closed_run=second, title="ordinary")
    open_one = _posting(conn, live, first, title="open")
    return {"a": a, "b": b, "first": first, "second": second, "ended_a": ended_a,
            "ended_b": ended_b, "ordinary": ordinary, "open": open_one}


def test_t18_sources_answers_the_no_route_status_with_every_row_key(conn):
    ids = _api_database(conn)
    answered = reads.sources(_db_path(conn))["no_route"]

    assert list(answered) == ["pending", "batches", "due_total", "without_route",
                              "wait_days", "limit"]
    assert answered == noroute.status(conn)
    assert (answered["wait_days"], answered["limit"]) == (28, 750)
    pending = answered["pending"]
    assert [(r["employer_id"], r["open_count"], r["days"], r["due"]) for r in pending] == [
        (ids["a"], 2, 3, False), (ids["b"], 3, 0, False)]
    assert all(tuple(r) == noroute.PENDING_KEYS for r in pending)
    assert all(isinstance(r["due"], bool) for r in pending)
    batches = answered["batches"]
    assert [(r["run_id"], r["employer_id"], r["ended"], r["still_ended"])
            for r in batches] == [(ids["second"], ids["b"], 1, 1),
                                  (ids["first"], ids["a"], 1, 1)]
    assert all(tuple(r) == noroute.BATCH_KEYS for r in batches)
    assert answered["without_route"] == 5
    assert answered["due_total"] == 0


def test_t18_the_row_flag_is_true_only_for_a_posting_the_rule_ended(conn):
    ids = _api_database(conn)
    path = _db_path(conn)
    answered = reads.postings(path, selection=ALL_POSTINGS)["postings"]
    flags = {p["id"]: p["no_route"] for p in answered}

    assert flags[ids["ended_a"]] is True
    assert flags[ids["ended_b"]] is True
    assert flags[ids["ordinary"]] is False
    assert flags[ids["open"]] is False
    assert all(type(value) is bool for value in flags.values())
    assert sorted(i for i, v in flags.items() if v) == sorted(
        [ids["ended_a"], ids["ended_b"]])
    for verb_args in ({}, {"text": True}):
        for name, want in (("ended_a", True), ("ordinary", False), ("open", False)):
            one = reads.posting(path, ids[name], **verb_args)["posting"]
            assert one["no_route"] is want, (name, verb_args)


def test_t18_the_web_page_and_the_api_flag_the_same_postings(conn):
    ids = _api_database(conn)
    page = facets.page(conn, facets.Selection(**ALL_POSTINGS))
    assert {p["id"]: p["no_route"] for p in page} == {
        ids["ended_a"]: 1, ids["ended_b"]: 1, ids["ordinary"]: 0, ids["open"]: 0,
        **{p["id"]: 0 for p in page
           if p["id"] not in (ids["ended_a"], ids["ended_b"])}}
    answered = reads.postings(_db_path(conn), selection=ALL_POSTINGS)["postings"]
    assert {p["id"]: p["no_route"] for p in answered} == {
        p["id"]: bool(p["no_route"]) for p in page}


def test_t18_a_posting_closed_again_later_is_no_longer_flagged(conn):
    ids = _api_database(conn)
    later = _run(conn, 40)
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?",
                 (later, ids["ended_a"]))
    conn.commit()
    one = reads.posting(_db_path(conn), ids["ended_a"])["posting"]
    assert one["no_route"] is False


def test_t18_the_verbs_answer_on_a_database_without_the_tables(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(str(path))
    old.executescript(_schema_without_no_route())
    old.executescript("""
        INSERT INTO employer (id, key, display_name) VALUES (1, 'a', 'Employer a');
        INSERT INTO run (id, started_at, trigger, state)
          VALUES (1, '2026-09-01T05:00:00+00:00', 'schedule', 'finished');
        INSERT INTO posting (id, employer_id, title, title_norm, first_seen_run,
                             last_seen_run) VALUES (1, 1, 'Engineer', 'engineer', 1, 1);
    """)
    old.commit()
    old.close()

    answered = reads.sources(path)["no_route"]
    assert answered == {"pending": [], "batches": [], "due_total": 0,
                        "without_route": 0, "wait_days": 28, "limit": 750}
    listed = reads.postings(path, selection=ALL_POSTINGS)["postings"]
    assert [(p["id"], p["no_route"]) for p in listed] == [(1, False)]
    assert reads.posting(path, 1)["posting"]["no_route"] is False
    assert reads.posting(path, 1, text=True)["posting"]["no_route"] is False


# --- T16 and T17: the card and the insights ------------------------------------

@pytest.fixture
def web(tmp_path, monkeypatch, offline_config):
    """The real web application over its own database: yields the connection and the
    application module, from which a test builds the app and its test client."""
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    import importlib

    from vedetta.web import app as app_module
    importlib.reload(app_module)
    cfg = config_mod.load(tmp_path, offline_config)
    connection = db.connect(cfg.db_path)
    yield connection, app_module
    connection.close()


def _cards(body: str) -> dict[str, str]:
    """The page cut into its cards, keyed by the title each one shows."""
    cards = {}
    for chunk in body.split('<li class="card')[1:]:
        title = chunk.split('rel="noopener">', 1)[1].split("</a>", 1)[0]
        assert title not in cards
        cards[title] = chunk.split("</li>", 1)[0]
    return cards


def test_t16_each_card_says_ended_closed_or_nothing(web):
    conn, app_module = web
    employer = _employer(conn, "card")
    seen = _run(conn, 0)
    for _ in range(3):
        _run(conn, 1)
    ordinary_run = _run(conn, 2)
    ended_run = _run(conn, 3)
    assert len({seen, ordinary_run, ended_run}) == 3
    _ended_by_rule(conn, employer, seen, ended_run, "Ended one")
    _posting(conn, employer, seen, closed_run=ordinary_run, title="Closed one")
    _posting(conn, employer, seen, title="Open one")
    application = app_module.create_app()
    application.config.update(TESTING=True)

    body = application.test_client().get("/postings?scope=all&state=all").data.decode()
    cards = _cards(body)

    assert sorted(cards) == ["Closed one", "Ended one", "Open one"]
    ended, closed, opened = cards["Ended one"], cards["Closed one"], cards["Open one"]
    assert ended.count("Ended: no route (run %d)" % ended_run) == 1
    assert ended.count("Ended: no route") == 1
    assert ">Closed<" not in ended
    assert closed.count(">Closed<") == 1
    assert "Ended" not in closed and "no route" not in closed
    assert "Ended" not in opened and "Closed" not in opened
    assert body.count("Ended: no route") == 1


# --- T15: the dashboard block -----------------------------------------------------

SWITCHED_OFF = ("The no-route rule is switched off in the settings (key no_route): "
                "nothing is ended and the count is paused.")
EXPLAINED = ("These employers have open postings and no enabled, verified source. "
             "After 28 run days of notice their open postings are ended.")


def _tile(body: str) -> int:
    """The number on the dashboard's open-postings tile."""
    return int(re.search(
        r'<div class="n">(\d+)</div><div class="k">open postings', body).group(1))


def _block_of(body: str) -> str:
    """The dashboard's To be ended block, up to the next heading ("" when absent)."""
    heading = "<h2>To be ended (no route)</h2>"
    if heading not in body:
        return ""
    return body.split(heading, 1)[1].split("<h2>", 1)[0]


def _cells_of(block: str, employer: str, run: int | None = None) -> list[str]:
    """The cells of the one row of `block` that names `employer` (and, for a batch, run
    `run`), as text: each row is cut out of the page and read on its own."""
    rows = [chunk.split("</tr>", 1)[0] for chunk in block.split("<tr>")[1:]]
    rows = [r for r in rows if f"<td>{employer}</td>" in r
            and (run is None or f"<td>run {run}</td>" in r)]
    assert len(rows) == 1, (employer, run, rows)
    return [re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", rows[0], re.S)]


def _dashboard_world(conn) -> dict[str, int]:
    """Four employers with no route and open postings, all last polled on DAY0: `a` (2
    postings) listed on 28 dates already, `b` (3) on 27, `p` (4) on 5 and `q` (1) on 9.
    A scheduled run ends `a`; the next, which counts the date the first one wrote, ends
    `b`."""
    ids, _anchor = _waiting(conn, {"a": (2, 28), "b": (3, 27), "p": (4, 5), "q": (1, 9)})
    return ids


def _client(app_module):
    application = app_module.create_app()
    application.config.update(TESTING=True)
    return application.test_client()


def test_t15_the_dashboard_block_shows_what_the_digest_of_the_last_run_shows(
        web, tmp_path):
    conn, app_module = web
    ids = _dashboard_world(conn)
    client = _client(app_module)
    before = _tile(client.get("/").data.decode())
    first_run, first = _scheduled(conn, tmp_path)
    second_run, second = _scheduled(conn, tmp_path)
    assert [r["employer_id"] for r in first["no_route"]["ended"]] == [ids["a"]]
    assert [r["employer_id"] for r in second["no_route"]["ended"]] == [ids["b"]]

    body = client.get("/").data.decode()
    block = _block_of(body)

    # The open tile fell by what the rule ended.
    assert _tile(body) == before - 2 - 3
    # One pending row per employer still waiting, with the numbers of the digest.
    digest = render.render_text(second).splitlines()
    assert _block(digest, "TO BE ENDED")[1:-1] == [
        f"  Employer p: 4 open postings, last polled {_day(0)} - listed on 6 run days "
        "of 28",
        f"  Employer q: 1 open posting, last polled {_day(0)} - listed on 10 run days "
        "of 28"]
    assert _cells_of(block, "Employer p") == ["Employer p", "4", _day(0), "6 of 28"]
    assert _cells_of(block, "Employer q") == ["Employer q", "1", _day(0), "10 of 28"]
    assert block.count("<td>Employer p</td>") == block.count("<td>Employer q</td>") == 1
    # One batch row per run that ended something, with the numbers of its digest.
    for run, report, name, count in ((first_run, first, "a", 2),
                                     (second_run, second, "b", 3)):
        assert f"  Employer {name}: {count} ended - last seen" in "\n".join(
            render.render_text(report).splitlines())
        assert _cells_of(block, f"Employer {name}", run) == [
            f"run {run}", f"Employer {name}", str(count), str(count)]
    assert block.count("<td>run ") == 2
    assert SWITCHED_OFF not in block

    # "Still ended" reads 0 for a batch whose postings were restored since.
    for posting in _postings_of(conn, ids["a"]):
        conn.execute("UPDATE posting SET closed_run = NULL WHERE id = ?", (posting,))
        _event(conn, second_run, posting, ids["a"], "restored")
    block = _block_of(client.get("/").data.decode())
    assert _cells_of(block, "Employer a", first_run) == [
        f"run {first_run}", "Employer a", "2", "0"]
    assert _cells_of(block, "Employer b", second_run) == [
        f"run {second_run}", "Employer b", "3", "3"]


def test_t15_with_the_switch_off_the_block_lists_batches_and_no_pending_rows(
        web, tmp_path, offline_config):
    conn, app_module = web
    _dashboard_world(conn)
    first_run, _first = _scheduled(conn, tmp_path)
    client = _client(app_module)
    assert SWITCHED_OFF not in _block_of(client.get("/").data.decode())
    example = (Path(offline_config) / "settings.example.yaml").read_text(encoding="utf-8")
    (Path(offline_config) / "settings.yaml").write_text(
        example + "\nno_route:\n  enabled: false\n", encoding="utf-8")

    block = _block_of(client.get("/").data.decode())

    assert block.count(SWITCHED_OFF) == 1
    assert "<td>Employer b</td>" not in block and "<td>Employer p</td>" not in block
    assert "Run days listed" not in block
    assert _cells_of(block, "Employer a", first_run) == [
        f"run {first_run}", "Employer a", "2", "2"]
    assert block.index(SWITCHED_OFF) < block.index("<td>run ")


def test_t15_before_any_ending_the_block_has_pending_rows_and_no_batch_table(web):
    """Run days print capped at 28; an employer never polled says so; the postings
    link goes to the employer's own list."""
    conn, app_module = web
    ids, _anchor = _waiting(conn, {"p": (4, 5), "c": (2, 30)})
    never = _employer(conn, "never")
    _posting(conn, never, _run(conn, 0, hour=4), title="Unpolled")
    client = _client(app_module)

    block = _block_of(client.get("/").data.decode())

    assert _cells_of(block, "Employer p") == ["Employer p", "4", _day(0), "5 of 28"]
    assert _cells_of(block, "Employer c") == ["Employer c", "2", _day(0), "28 of 28"]
    assert _cells_of(block, "Employer never") == ["Employer never", "1", "never", "0 of 28"]
    assert 'href="/postings?employer=p&amp;scope=all"' in block
    assert "Still ended" not in block and SWITCHED_OFF not in block
    assert " ".join(block.split()).count(EXPLAINED) == 1


def test_t15_still_ended_reads_0_after_a_run_with_the_switch_off_restored_the_batch(
        web, tmp_path):
    """The rule's own restore, not a hand edit: a scheduled run ends `a`, the next one
    runs with `no_route.enabled: false` and reopens both postings."""
    conn, app_module = web
    ids, _anchor = _waiting(conn, {"a": (2, 28)})
    first_run, first = _scheduled(conn, tmp_path)
    assert [r["employer_id"] for r in first["no_route"]["ended"]] == [ids["a"]]
    client = _client(app_module)
    assert _cells_of(_block_of(client.get("/").data.decode()), "Employer a",
                     first_run) == [f"run {first_run}", "Employer a", "2", "2"]

    _off_run, off = _scheduled(conn, tmp_path, enabled=False)
    assert [(r["employer_id"], r["restored"], r["why"])
            for r in off["no_route"]["restored"]] == [(ids["a"], 2, "rule switched off")]

    block = _block_of(client.get("/").data.decode())
    assert _cells_of(block, "Employer a", first_run) == [
        f"run {first_run}", "Employer a", "2", "0"]
    assert block.count("<td>run ") == 1


def test_t15_with_the_switch_off_and_no_batch_the_block_says_so_and_lists_nothing(
        web, offline_config):
    """Employers waiting, nothing ever ended, the switch off: the block is there, with
    the switched-off sentence once and no pending row."""
    conn, app_module = web
    _waiting(conn, {"p": (4, 5), "q": (1, 9)})
    client = _client(app_module)
    assert _cells_of(_block_of(client.get("/").data.decode()), "Employer p") == [
        "Employer p", "4", _day(0), "5 of 28"]
    example = (Path(offline_config) / "settings.example.yaml").read_text(encoding="utf-8")
    (Path(offline_config) / "settings.yaml").write_text(
        example + "\nno_route:\n  enabled: false\n", encoding="utf-8")

    body = client.get("/").data.decode()
    block = _block_of(body)

    assert body.count("<h2>To be ended (no route)</h2>") == 1
    assert block.count(SWITCHED_OFF) == 1
    assert "<tr>" not in block and "Run days listed" not in block
    assert "Still ended" not in block


def test_t15_with_only_batches_and_nothing_pending_the_block_lists_the_batches(
        web, tmp_path):
    conn, app_module = web
    _waiting(conn, {"a": (2, 28)})
    run, report = _scheduled(conn, tmp_path)
    assert report["no_route"]["pending"] == []
    client = _client(app_module)

    block = _block_of(client.get("/").data.decode())

    assert _cells_of(block, "Employer a", run) == [f"run {run}", "Employer a", "2", "2"]
    assert "Run days listed" not in block and SWITCHED_OFF not in block


def test_t15_with_nothing_pending_and_no_batch_there_is_no_block(web):
    conn, app_module = web
    employer = _employer(conn, "plain")
    _source(conn, employer)
    _posting(conn, employer, _run(conn, 0))
    client = _client(app_module)

    body = client.get("/").data.decode()

    assert "To be ended (no route)" not in body
    assert _tile(body) == 1


def _cannot_run(message: str) -> str:
    return (f"The no-route rule cannot run: {message} in the settings. Nothing is ended "
            "and nothing is restored until this is corrected.")


def _write_settings(offline_config, block: str) -> None:
    example = (Path(offline_config) / "settings.example.yaml").read_text(encoding="utf-8")
    (Path(offline_config) / "settings.yaml").write_text(example + "\n" + block,
                                                        encoding="utf-8")


@pytest.mark.parametrize("block, message", [
    ("no_route: 'off'\n", "'no_route' must be a mapping, or true or false"),
    ("no_route:\n  enabled: 'false'\n", "'no_route.enabled' must be true or false"),
], ids=["string", "enabled-string"])
def test_t15_unreadable_settings_answer_200_and_say_the_rule_cannot_run(
        web, offline_config, block, message):
    """Nothing pending and no batch: the block is there all the same, with the
    sentence in place of the switched-off one."""
    _conn, app_module = web
    client = _client(app_module)
    _write_settings(offline_config, block)

    answer = client.get("/")

    assert answer.status_code == 200
    body = answer.data.decode()
    block_text = " ".join(html.unescape(_block_of(body)).split())
    assert body.count("<h2>To be ended (no route)</h2>") == 1
    assert block_text.count(" ".join(_cannot_run(message).split())) == 1
    assert SWITCHED_OFF not in block_text and "<tr>" not in block_text


def test_t15_unreadable_settings_with_pending_and_batches_list_the_batches_only(
        web, tmp_path, offline_config):
    conn, app_module = web
    _dashboard_world(conn)
    first_run, _first = _scheduled(conn, tmp_path)
    client = _client(app_module)
    _write_settings(offline_config, "no_route: 'off'\n")

    answer = client.get("/")

    assert answer.status_code == 200
    block = _block_of(answer.data.decode())
    flat = " ".join(html.unescape(block).split())
    assert flat.count(" ".join(_cannot_run(NOT_A_SWITCH).split())) == 1
    assert SWITCHED_OFF not in flat and "Run days listed" not in block
    assert _cells_of(block, "Employer a", first_run) == [
        f"run {first_run}", "Employer a", "2", "2"]


@pytest.mark.parametrize("block", ["", "no_route: false\n", "no_route: true\n",
                                   "no_route:\n  enabled: false\n"],
                         ids=["absent", "bare-false", "bare-true", "enabled-false"])
def test_t15_readable_settings_say_nothing_about_the_rule_not_running(
        web, offline_config, block):
    conn, app_module = web
    _waiting(conn, {"p": (4, 5)})
    client = _client(app_module)
    _write_settings(offline_config, block)

    answer = client.get("/")

    assert answer.status_code == 200
    body = answer.data.decode()
    assert "cannot run" not in body
    assert "<h2>To be ended (no route)</h2>" in body


def _batches_world(conn, count: int) -> list[tuple[int, int]]:
    """`count` batches over `count - 1` runs: each run but the last ends one posting of
    its own employer, and the last run ends one posting of each of two employers, made
    in the reverse of their name order. Returns the (run_id, employer_id) of every
    batch in the order `status` lists them: newest run first, then by name."""
    seen = _run(conn, 0)
    runs = [_run(conn, 1 + n // 2) for n in range(count - 1)]
    older = []
    for n, run_id in enumerate(runs[:-1]):
        employer = _employer(conn, f"e{n:03d}")
        _ended_by_rule(conn, employer, seen, run_id, f"Role {n}")
        older.append((runs[n], employer))
    last = {}
    for key in ("z-last", "a-last"):
        last[key] = _employer(conn, key)
        _ended_by_rule(conn, last[key], seen, runs[-1], f"Role {key}")
    return ([(runs[-1], last["a-last"]), (runs[-1], last["z-last"])]
            + list(reversed(older)))


def test_status_lists_the_50_newest_batches_of_51_in_their_order(conn):
    expected = _batches_world(conn, 51)
    assert len(expected) == 51 and len(set(expected)) == 51

    batches = noroute.status(conn)["batches"]

    assert noroute.BATCHES_SHOWN == 50
    assert [(b["run_id"], b["employer_id"]) for b in batches] == expected[:50]
    assert expected[-1] not in [(b["run_id"], b["employer_id"]) for b in batches]


def test_status_lists_every_batch_when_there_are_exactly_50(conn):
    expected = _batches_world(conn, 50)

    batches = noroute.status(conn)["batches"]

    assert [(b["run_id"], b["employer_id"]) for b in batches] == expected


def test_t15_the_batch_table_names_its_cap_when_it_is_full(web, tmp_path,
                                                           monkeypatch):
    conn, app_module = web
    _waiting(conn, {"a": (2, 28)})
    _scheduled(conn, tmp_path)
    client = _client(app_module)

    block = _block_of(client.get("/").data.decode())

    assert "most recent batches" not in block
    monkeypatch.setattr(noroute, "BATCHES_SHOWN", 1)
    block = _block_of(client.get("/").data.decode())
    assert block.count("The 1 most recent batches are listed.") == 1
    assert block.index("The 1 most recent") < block.index("<td>run ")


def test_t15_the_cap_is_named_only_when_the_list_is_cut_at_it(web, tmp_path,
                                                              monkeypatch):
    conn, app_module = web
    _dashboard_world(conn)
    _scheduled(conn, tmp_path)
    _scheduled(conn, tmp_path)
    client = _client(app_module)

    # Two batches, room for 50: the list is not cut, so no cap is mentioned.
    block = _block_of(client.get("/").data.decode())
    assert block.count("<td>run ") == 2
    assert "most recent batches" not in block
    # Two batches and a cap of 2: the list is at the cap, and it says so.
    monkeypatch.setattr(noroute, "BATCHES_SHOWN", 2)
    block = _block_of(client.get("/").data.decode())
    assert block.count("<td>run ") == 2
    assert block.count("The 2 most recent batches are listed.") == 1


def test_t15_the_switch_off_sentence_holds_for_a_bare_false_too(web, offline_config):
    conn, app_module = web
    _waiting(conn, {"p": (4, 5)})
    client = _client(app_module)
    example = (Path(offline_config) / "settings.example.yaml").read_text(encoding="utf-8")
    (Path(offline_config) / "settings.yaml").write_text(
        example + "\nno_route: false\n", encoding="utf-8")

    block = _block_of(client.get("/").data.decode())

    assert block.count(SWITCHED_OFF) == 1
    assert "no_route.enabled" not in block


def test_t15_with_no_batch_the_dashboard_does_not_say_how_many_are_listed(web):
    conn, app_module = web
    _waiting(conn, {"p": (4, 5)})
    client = _client(app_module)

    assert "most recent batches" not in client.get("/").data.decode()


def test_t17_insights_leave_out_what_the_rule_ended_and_keep_ordinary_closures(
        conn, monkeypatch):
    monkeypatch.setattr(insights, "_today", lambda: DAY0 + timedelta(days=30))
    first = _run(conn, 0)
    rule_run = _run(conn, 1)
    later_run = _run(conn, 2)
    a = _employer(conn, "a")
    _ended_by_rule(conn, a, first, rule_run, "rule 1")
    _ended_by_rule(conn, a, first, rule_run, "rule 2")
    _posting(conn, a, first, closed_run=later_run, title="ordinary")
    _posting(conn, a, first, closed_run=rule_run, title="ordinary in the rule's run")
    # Ended by the rule, restored, then closed again by the ordinary rule: counted.
    again = _ended_by_rule(conn, a, first, rule_run, "again")
    conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?", (later_run, again))
    conn.commit()
    b = _employer(conn, "b")
    _posting(conn, b, first, closed_run=later_run, title="b closed 1")
    _posting(conn, b, first, closed_run=rule_run, title="b closed 2")
    _posting(conn, b, first, title="b open")

    rows = {r["key"]: r for r in insights.employer_activity(conn, weeks=8)}

    assert (rows["a"]["appeared"], rows["a"]["closed"], rows["a"]["net"]) == (5, 3, 2)
    assert (rows["b"]["appeared"], rows["b"]["closed"], rows["b"]["net"]) == (3, 2, 1)


# --- T19: the switch in the settings file ----------------------------------------------
#
# The run-level and module-level halves of T19 are above (the restore and close-out
# steps, the run, the dashboard). Here: what the settings file accepts and refuses under
# `no_route`, through `configstore.validate`, the save path and `config-check settings`;
# the digest of a scheduled run with the switch off; and a settings file that saves with
# `enabled: false`, loaded by the real loader, switching the rule off.

# The unknown key the refusal below uses; the whitelist mutant adds exactly this key.
UNKNOWN_NO_ROUTE_KEY = "no_route.wait_days"

NOT_A_MAPPING = "'no_route' must be a mapping, or true or false"
NOT_A_BOOLEAN = "'no_route.enabled' must be true or false"


def _settings_text(block: str) -> str:
    """The shipped settings example with `block` appended."""
    example = Path(__file__).resolve().parent.parent / "config" / "settings.example.yaml"
    return example.read_text(encoding="utf-8") + "\n" + block


def _refusal(block: str) -> str:
    from vedetta import configstore
    with pytest.raises(configstore.ConfigError) as caught:
        configstore.validate("settings", _settings_text(block))
    return str(caught.value)


@pytest.mark.parametrize("block, enabled", [
    ("no_route:\n  enabled: true\n", True),
    ("no_route:\n  enabled: false\n", False),
    ("no_route: {}\n", None),
    ("no_route:\n", None),
], ids=["on", "off", "empty", "null"])
def test_t19_a_settings_file_with_the_switch_is_accepted(block, enabled):
    from vedetta import configstore
    doc = configstore.validate("settings", _settings_text(block))
    assert "no_route" in doc
    assert (doc["no_route"] or {}).get("enabled") is enabled


def test_t19_an_unknown_key_under_no_route_is_refused_and_named():
    message = _refusal("no_route:\n  enabled: false\n  wait_days: 10\n")
    assert message.startswith("nothing in this program reads these keys")
    listed = [line.strip() for line in message.splitlines() if line.startswith("  ")]
    assert [line.split("  - ")[0] for line in listed] == [UNKNOWN_NO_ROUTE_KEY]


@pytest.mark.parametrize("value", ["'true'", "'off'", "'false'", "[true]", "7", "0"],
                         ids=["string-true", "string-off", "string", "list", "number",
                              "zero"])
def test_t19_no_route_that_is_neither_a_mapping_nor_a_boolean_is_refused(value):
    assert _refusal(f"no_route: {value}\n") == NOT_A_MAPPING


@pytest.mark.parametrize("block, value", [
    ("no_route: false\n", False),
    ("no_route: true\n", True),
    ("no_route: off\n", False),
], ids=["false", "true", "yaml-off"])
def test_t19_a_bare_boolean_switch_is_accepted(block, value):
    """A file the run reads as the switch also saves (ADR-0022). `off` is YAML's
    false."""
    from vedetta import configstore
    assert configstore.validate("settings", _settings_text(block))["no_route"] is value


def test_t19_a_bare_false_saves_and_config_check_accepts_it(tmp_path, offline_config):
    from vedetta import configstore
    config_dir = tmp_path / "saved"
    config_dir.mkdir()
    text = _settings_text("no_route: false\n")
    configstore.save(config_dir, "settings", text, None)
    assert (config_dir / "settings.yaml").read_text(encoding="utf-8") == text
    check = reads.config_check(tmp_path / "absent.db", offline_config, "settings", text)
    assert (check["would_save"], check["error"]) == (True, None)


@pytest.mark.parametrize("value", ["'false'", "'true'", "0", "1", "null", "no_route",
                                   "[false]"],
                         ids=["string-false", "string-true", "zero", "one", "null",
                              "string", "list"])
def test_t19_no_route_enabled_that_is_not_a_boolean_is_refused(value):
    assert _refusal(f"no_route:\n  enabled: {value}\n") == NOT_A_BOOLEAN


def test_t19_the_save_path_refuses_what_validate_refuses_and_keeps_the_file(tmp_path):
    from vedetta import configstore
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    good = _settings_text("no_route:\n  enabled: false\n")
    configstore.save(config_dir, "settings", good, None)
    for block, expected in (("no_route:\n  enabled: 'false'\n", NOT_A_BOOLEAN),
                            ("no_route: 'false'\n", NOT_A_MAPPING)):
        with pytest.raises(configstore.ConfigError) as caught:
            configstore.save(config_dir, "settings", _settings_text(block), None)
        assert str(caught.value) == expected
    assert (config_dir / "settings.yaml").read_text(encoding="utf-8") == good


def test_t19_config_check_settings_answers_the_switch_and_its_refusals(tmp_path,
                                                                        offline_config):
    """The API verb `config-check settings`: the switch turned off would save, and is
    the one change; a string for `enabled` and an unknown key would not, with the
    reason."""
    database = tmp_path / "absent.db"
    off = reads.config_check(database, offline_config, "settings",
                             _settings_text("no_route:\n  enabled: false\n"))
    assert (off["would_save"], off["error"]) == (True, None)
    assert off["effect"]["changes"] == [
        {"key": "no_route.enabled", "was": None, "now": False}]
    text = reads.config_check(database, offline_config, "settings",
                              _settings_text("no_route:\n  enabled: 'false'\n"))
    assert (text["would_save"], text["error"], text["effect"]) == (
        False, NOT_A_BOOLEAN, None)
    unknown = reads.config_check(database, offline_config, "settings",
                                 _settings_text("no_route:\n  wait_days: 10\n"))
    assert unknown["would_save"] is False and unknown["effect"] is None
    assert f"\n  {UNKNOWN_NO_ROUTE_KEY}" in unknown["error"]


def test_t19_a_saved_enabled_false_loaded_by_the_real_loader_switches_the_rule_off(
        tmp_path, offline_config):
    from vedetta import configstore
    loaded = config_mod.load(tmp_path, offline_config)
    assert "no_route" not in loaded.settings
    assert noroute.switched_on(loaded) is True
    text = _settings_text("no_route:\n  enabled: false\n")
    configstore.validate("settings", text)
    (Path(offline_config) / "settings.yaml").write_text(text, encoding="utf-8")
    loaded = config_mod.load(tmp_path, offline_config)
    assert loaded.sources_used["settings"] == "settings.yaml"
    assert noroute.switched_on(loaded) is False


def test_t19_the_shipped_example_documents_the_switch_and_validates_uncommented():
    from vedetta import configstore
    example = (Path(__file__).resolve().parent.parent / "config"
               / "settings.example.yaml").read_text(encoding="utf-8")
    commented = "# no_route:\n#   enabled: true\n"
    assert example.count(commented) == 1
    assert "ADR-0022" in example
    assert "no_route" not in configstore.validate("settings", example)
    uncommented = example.replace(commented, "no_route:\n  enabled: true\n")
    assert configstore.validate("settings", uncommented)["no_route"] == {"enabled": True}


def test_t19_with_the_switch_off_the_digest_has_no_to_be_ended_block_and_no_day_one_bit(
        conn, tmp_path, monkeypatch):
    """Employers are pending and the postings without a route exceed the limit: with
    the switch off the run's digest lists nothing to be ended and its subject has no
    day-one bit. The same world with the switch on shows both."""
    monkeypatch.setattr(noroute, "LIMIT", 2)
    _waiting(conn, {"a": (2, 5), "b": (2, 3)})

    _off_run, off = _scheduled(conn, tmp_path, enabled=False)

    assert off["no_route"]["state"] == "off"
    lines = render.render_text(off).splitlines()
    assert not any(line.startswith("TO BE ENDED") for line in lines)
    assert "without a route" not in render.subject(off)

    _on_run, on = _scheduled(conn, tmp_path)

    assert on["no_route"]["state"] == "acted"
    lines = render.render_text(on).splitlines()
    assert sum(line.startswith("TO BE ENDED") for line in lines) == 1
    assert re.search(r", \d+ postings without a route$", render.subject(on))
