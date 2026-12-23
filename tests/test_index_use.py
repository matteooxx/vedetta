"""The statements the two lookup indexes were added for use them, and the platform a
rebuilt digest names stays the one of the posting's lowest-id sighting.

Each statement is read from the code as it runs, through the connection's trace
callback (which hands over the SQL with its values bound), and its query plan is
asked of SQLite. The assertion is on the index named in the plan, "USING INDEX x" or
"USING COVERING INDEX x", and on the absence of a SCAN of the table, never on the
whole plan line, which differs between SQLite versions.

Every employer here is invented.
"""
from __future__ import annotations

import re

import pytest

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta.api import reads
from vedetta.digest import rebuild, status

POSTING = 10      # sighted by two sources of one employer, on two platforms


def _world(path, sightings):
    """One employer with two sources, `early-board` (id 1) and `later-board` (id 2),
    two finished runs, three postings first seen on run 2, and `sightings` as
    (id, run, source, posting) inserted in the order given."""
    conn = db_mod.connect(path)
    conn.execute("INSERT INTO employer (id, key, display_name) "
                 "VALUES (1, 'example-corp', 'Example Corp')")
    for source_id, platform in ((1, "early-board"), (2, "later-board")):
        conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                     "verified_on) VALUES (?, 1, ?, ?, '2026-12-22')",
                     (source_id, platform, f"examplecorp-{source_id}"))
    for run_id in (1, 2):
        conn.execute("INSERT INTO run (id, started_at, finished_at, trigger, state) "
                     "VALUES (?, '2026-12-22T05:00:00Z', '2026-12-22T05:10:00Z', "
                     "'schedule', 'finished')", (run_id,))
    for posting_id, title in ((POSTING, "Platform Engineer"), (11, "Data Engineer"),
                              (12, "Site Reliability Engineer")):
        conn.execute("INSERT INTO posting (id, employer_id, title, title_norm, "
                     "first_seen_run, last_seen_run) VALUES (?, 1, ?, ?, 2, 2)",
                     (posting_id, title, title.lower()))
    for sighting_id, run_id, source_id, posting_id in sightings:
        conn.execute("INSERT INTO sighting (id, run_id, source_id, posting_id, "
                     "platform_key, content_hash) VALUES (?, ?, ?, ?, ?, 'h')",
                     (sighting_id, run_id, source_id, posting_id, f"key-{sighting_id}"))
    conn.commit()
    return conn


# The posting's lowest-id sighting is 3, from `early-board`; 7 is from `later-board`.
SIGHTINGS = [(7, 2, 2, POSTING), (5, 2, 2, 11), (1, 1, 1, 12), (3, 2, 1, POSTING),
             (9, 2, 1, 11), (2, 2, 2, 12)]


def _plan(conn, sql) -> list[str]:
    return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def _traced(conn, call) -> list[str]:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        call()
    finally:
        conn.set_trace_callback(None)
    return statements


def _one(statements, *parts) -> str:
    found = [s for s in statements if all(part in s for part in parts)]
    assert found, f"no statement holds {parts}"
    return found[0]


def _uses(detail: str, index: str) -> bool:
    return re.search(rf"USING (COVERING )?INDEX {index}\b", detail) is not None


@pytest.fixture()
def cfg(tmp_path, offline_config):
    return config_mod.load(tmp_path, offline_config)


def test_the_rebuild_reads_the_platform_through_the_index_without_a_sort(tmp_path, cfg):
    conn = _world(tmp_path / "v.db", SIGHTINGS)
    try:
        statements = _traced(conn, lambda: rebuild.report_for(conn, cfg, 2))
        lookup = _one(statements, "SELECT s.platform FROM sighting g",
                      f"g.posting_id = {POSTING}")
        plan = _plan(conn, lookup)
    finally:
        conn.close()
    assert any(_uses(d, "sighting_posting") for d in plan), plan
    assert not any(d.startswith("SCAN g") for d in plan), plan
    assert not any("TEMP B-TREE" in d for d in plan), plan


def test_the_counts_of_finished_runs_read_the_first_seen_index(tmp_path):
    conn = _world(tmp_path / "v.db", SIGHTINGS)
    try:
        statements = _traced(conn, lambda: status.finished_runs(conn))
        counts = _one(statements, "FROM run r WHERE r.state = 'finished'")
        plan = _plan(conn, counts)
    finally:
        conn.close()
    # Two subqueries, one count each, and both on the index.
    assert sum(_uses(d, "posting_first_seen") for d in plan) == 2, plan
    assert not any(d.startswith("SCAN p") for d in plan), plan


def test_the_api_posting_read_lists_the_sightings_through_the_index(tmp_path,
                                                                     monkeypatch):
    path = tmp_path / "v.db"
    _world(path, SIGHTINGS).close()
    statements: list[str] = []
    opened = reads._open

    def traced_open(db_path):
        conn = opened(db_path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(reads, "_open", traced_open)
    answer = reads.posting(path, POSTING)
    assert [s["source_id"] for s in answer["sightings"]] == [1, 2]
    listing = _one(statements, "FROM sighting g JOIN source s",
                   f"g.posting_id = {POSTING}")
    conn = db_mod.connect(path)
    try:
        plan = _plan(conn, listing)
    finally:
        conn.close()
    assert any(_uses(d, "sighting_posting") for d in plan), plan
    assert not any(d.startswith("SCAN g") for d in plan), plan


@pytest.mark.parametrize("order", ["as-listed", "reversed"])
def test_the_rebuild_names_the_platform_of_the_lowest_id_sighting(tmp_path, cfg,
                                                                   order):
    """Whatever order the rows went in, the posting sighted by both sources is named
    after the source of its sighting 3, not of its sighting 7."""
    sightings = SIGHTINGS if order == "as-listed" else SIGHTINGS[::-1]
    conn = _world(tmp_path / "v.db", sightings)
    try:
        report = rebuild.report_for(conn, cfg, 2)
    finally:
        conn.close()
    platforms = {p["posting_id"]: p["platform"]
                 for bucket in ("new", "seeded", "excluded") for p in report[bucket]}
    assert platforms == {POSTING: "early-board", 11: "later-board",
                         12: "early-board"}
