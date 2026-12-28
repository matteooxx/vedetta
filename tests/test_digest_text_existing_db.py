"""An existing database gains `digest_text` and keeps every row it held.

`digest_text` is a new table in SCHEMA, created by `CREATE TABLE IF NOT EXISTS` on every
`db.connect`, with no entry in MIGRATIONS. The current SCHEMA with its statements taken
out stands for a database created before it.
"""
from __future__ import annotations

import sqlite3

from vedetta import db

COLUMNS = ["id", "run_id", "composed_at", "action", "rebuilt", "subject", "body",
           "sent_at"]

# From the comment that opens the table's statements to the end of its index.
DDL_START = "-- Every digest text `dispatch` composed"
DDL_LAST = "CREATE INDEX IF NOT EXISTS digest_text_run"


def _shape(conn: sqlite3.Connection):
    """(columns, primary key, NOT NULL columns, index columns), or None for no table."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'digest_text'").fetchone() is None:
        return None
    info = list(conn.execute("PRAGMA table_info(digest_text)"))
    index = [r[2] for r in conn.execute("PRAGMA index_info(digest_text_run)")]
    return ([r[1] for r in info], [r[1] for r in info if r[5]],
            [r[1] for r in info if r[3]], index)


EXPECTED = (COLUMNS, ["id"],
            ["run_id", "composed_at", "action", "rebuilt", "subject", "body"],
            ["run_id", "id"])


def _schema_without_digest_text() -> str:
    schema = db.SCHEMA
    assert schema.count(DDL_START) == 1, "the digest_text DDL does not start once"
    assert schema.count(DDL_LAST) == 1, "the digest_text index is not in SCHEMA once"
    start = schema.index(DDL_START)
    end = schema.index(";\n", schema.index(DDL_LAST)) + 2
    old = schema[:start] + schema[end:]
    assert "digest_text" not in old
    return old


def _snapshot(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")]


def test_a_fresh_database_has_the_digest_text_table(tmp_path):
    conn = db.connect(tmp_path / "fresh.db")
    try:
        assert _shape(conn) == EXPECTED
    finally:
        conn.close()


def test_an_existing_database_gains_digest_text_and_keeps_every_row(tmp_path):
    path = tmp_path / "existing.db"
    before = sqlite3.connect(str(path))
    try:
        before.executescript(_schema_without_digest_text())
        before.executescript("""
            INSERT INTO employer (id, key, display_name, channel)
              VALUES (1, 'emp-1', 'Employer One', 'private');
            INSERT INTO run (id, started_at, trigger, state, digest_sent)
              VALUES (1, '2026-11-01T05:00:00+00:00', 'schedule', 'finished', 1);
            INSERT INTO posting (id, employer_id, title, title_norm, url,
                                 first_seen_run, last_seen_run)
              VALUES (1, 1, 'Engineer', 'engineer', 'https://jobs.example.invalid/1', 1, 1);
        """)
        before.commit()
        assert _shape(before) is None
        tables = [r[0] for r in before.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        rows = {t: [tuple(r) for r in before.execute(f"SELECT * FROM {t} ORDER BY rowid")]
                for t in tables}
        assert sum(len(r) for r in rows.values()) == 3
    finally:
        before.close()

    conn = db.connect(path)
    try:
        assert _shape(conn) == EXPECTED
        assert conn.execute("SELECT count(*) FROM digest_text").fetchone()[0] == 0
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
