"""The no-route rule (ADR-0022, D15): postings of an employer with no route to poll.

The two tables the rule keeps, `no_route_event` and `no_route_notice`, are new tables,
so they need no entry in db.MIGRATIONS: `CREATE ... IF NOT EXISTS` in SCHEMA builds
them on a fresh database and on one that already exists. The schema checks below
prove both.
"""
from __future__ import annotations

import sqlite3

from vedetta import db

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
