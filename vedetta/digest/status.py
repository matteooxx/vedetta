"""Where each finished run's digest stands.

Moved out of `vedetta digest --list` so that the same classification can be read by
other callers. The states, in order of precedence:

    sent               the digest went out
    queued             the digest is in the outbox, waiting for delivery
    seeded, by design  a run on which every source was seeding when it started
    NEVER REPORTED     the run found postings for its digest and nobody was told
    nothing to report  the run found nothing new

A posting a run recorded as seeded is history, not news, and was never going to be in
its digest, so it does not make a run NEVER REPORTED: `seeded` counts those, by the
rule `rebuild.report_for` uses, and a run whose first-seen postings were all seeded
has nothing unreported. `first_seen` and `workable` still count every posting the run
saw first.
"""
from __future__ import annotations

from pathlib import Path

from . import outbox
from .rebuild import seeded_postings

SENT = "sent"
QUEUED = "queued"
SEEDED = "seeded, by design"
NEVER_REPORTED = "NEVER REPORTED"
NOTHING_TO_REPORT = "nothing to report"


def seeded_count(conn, run_id: int, seeding, first_seen: int) -> int:
    """How many of the postings first seen on this run it recorded as seeded."""
    if not first_seen:
        return 0
    return len(seeded_postings(conn, run_id, bool(seeding)))


def finished_runs(conn) -> list[dict]:
    """Every finished run, oldest first, with what it first saw."""
    rows = conn.execute(
        "SELECT r.id, r.started_at, r.trigger, r.digest_sent, r.seeding, "
        "       (SELECT COUNT(*) FROM posting p WHERE p.first_seen_run = r.id) "
        "         AS first_seen, "
        "       (SELECT COUNT(*) FROM posting p WHERE p.first_seen_run = r.id "
        "          AND p.workable = 1) AS workable "
        "FROM run r WHERE r.state = 'finished' ORDER BY r.id").fetchall()
    return [dict(row, seeded=seeded_count(conn, row["id"], row["seeding"],
                                          row["first_seen"])) for row in rows]


def queued_runs(db_path: str | Path) -> set[int]:
    """The runs whose digest is waiting in the outbox."""
    return {p.run_id for p in outbox.pending(db_path)}


def classify(row, queued) -> str:
    """The digest state of one row of `finished_runs`."""
    if row["digest_sent"]:
        return SENT
    elif row["id"] in queued:
        return QUEUED
    elif row["seeding"]:
        # What a seeding run first saw is somebody's back catalogue, never news.
        # Calling that a loss would bury the real ones.
        return SEEDED
    elif row["first_seen"] > row["seeded"]:
        return NEVER_REPORTED
    else:
        return NOTHING_TO_REPORT
