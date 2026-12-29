"""Rebuilding a run's digest from the database, after the fact.

The interface used to start runs that queued no digest. The postings were recorded
correctly, which is what makes the loss permanent by ordinary means: they are not
new any more, so no later run will mention them. 117 postings from one run and six
workable ones from another were sitting in the database, found, and unreported.

Everything the digest says about a run is still on disk - `posting.first_seen_run`
says which run saw a posting first, and the labels, places and skills were all
stored - so the report can be reassembled and sent late. Late is a great deal
better than never, and a recovery path for a digest that went missing is worth
having permanently: a lost digest is exactly the failure a reader cannot discover
by reading their digests.

One thing is reconstructed rather than recovered: a rule may override its
severity's weight, and that override is not stored on the label - only the rule
knows it. So the weights come from the rules file as it stands now. A rebuilt digest
therefore orders its postings by today's rules rather than by whatever the rules said
at the time, which for a digest a day late is the more useful of the two.

What cannot be recovered at all is `closed` - a count of postings that disappeared during
that run - because closures are recorded against the run that noticed them and
re-deriving the count would mean trusting the same reasoning twice. It is reported
as zero and the digest says the run was rebuilt, so nobody reads a rebuilt digest
as a live one. The NOT WATCHED list is left out of a rebuilt digest too, because it
describes the database as it is now and would be wrong for a past run.

Which postings were seeded is decided per source, as the run decided it, and not from
`run.seeding` alone. That flag says every source was seeding when the run started; a
run that polled the sources already watched plus one just added stores 0, although
the new source's postings were kept out of its digest as seeded. Read from the flag
alone, a rebuild mailed that back catalogue as new. A source was seeding on run N
when it has no sighting from a run before N (`run.is_seeding_source`, as of the
moment run N started), or when the flag is 1, which also covers `vedetta run --seed`.
A posting first seen on run N is seeded when the source that recorded it first on
run N was seeding: the one whose sighting is the posting's earliest, because the run
records a sighting the moment a poll creates a posting.
"""
from __future__ import annotations

from .. import noroute
from ..adapters.base import split_trace
from ..labels.engine import Label, score


def _labels_for(conn, posting_id: int, overrides: dict) -> list[Label]:
    rows = conn.execute(
        "SELECT rule_id, kind, severity, value, explain, produced_by, confidence "
        "FROM label WHERE posting_id=? ORDER BY id", (posting_id,)).fetchall()
    return [Label(rule_id=r["rule_id"], kind=r["kind"], severity=r["severity"],
                  explain=r["explain"], value=r["value"],
                  produced_by=r["produced_by"], confidence=r["confidence"],
                  weight=overrides.get(r["rule_id"])) for r in rows]


def _skills_for(conn, posting_id: int) -> str | None:
    rows = conn.execute(
        "SELECT term, have FROM posting_skill WHERE posting_id=? ORDER BY term",
        (posting_id,)).fetchall()
    if not rows:
        return None
    have = [r["term"] for r in rows if r["have"]]
    missing = [r["term"] for r in rows if not r["have"]]
    parts = []
    if have:
        parts.append("yours: " + ", ".join(have))
    if missing:
        parts.append("theirs: " + ", ".join(missing))
    return " | ".join(parts) or None


def seeding_sources(conn, run_id: int, stored: bool) -> set[int]:
    """The sources of this run that were seeding when it started: every one when the
    stored flag is up, otherwise each one without a sighting from an earlier run.

    Asked once per source, not per posting: `sighting` is the largest table. The
    sources are the ones that polled on the run or recorded a sighting on it, read
    from the `source_poll` and `sighting` keys that begin with the run's id."""
    sources = [row[0] for row in conn.execute(
        "SELECT source_id FROM source_poll WHERE run_id = ? "
        "UNION SELECT source_id FROM sighting WHERE run_id = ?", (run_id, run_id))]
    if stored:
        return set(sources)
    return {source_id for source_id in sources if conn.execute(
        "SELECT 1 FROM sighting WHERE source_id = ? AND run_id < ? LIMIT 1",
        (source_id, run_id)).fetchone() is None}


def seeded_postings(conn, run_id: int, stored: bool) -> set[int]:
    """The postings first seen on this run that it recorded as seeded: every one when
    the stored flag is up, otherwise those a seeding source created."""
    if stored:
        return {row[0] for row in conn.execute(
            "SELECT id FROM posting WHERE first_seen_run = ?", (run_id,))}
    seeding = seeding_sources(conn, run_id, False)
    if not seeding:
        return set()
    # The source of each posting's earliest sighting on this run, which is the one
    # whose poll created it. SQLite takes a bare column from the row MIN() chose. A
    # posting with no sighting on its first run cannot be placed and is not seeded:
    # it stays in the digest rather than out of it.
    return {row[0] for row in conn.execute(
        "SELECT g.posting_id, g.source_id, MIN(g.id) FROM sighting g "
        "JOIN posting p ON p.id = g.posting_id "
        "WHERE g.run_id = ? AND p.first_seen_run = ? GROUP BY g.posting_id",
        (run_id, run_id)) if row[1] in seeding}


def same_run_established(conn, run_id: int, seeding: set[int]) -> set[int]:
    """The postings that a source NOT seeding on this run sighted on this run: the
    seeded ones among them carry the digest's same-run note (D46).

    Which source creates a posting two sources list on one run depends on the
    polling order, so a posting a newly watched source happened to reach first is
    filed as seeded although a source already watched listed it too, and it may be
    news. `seeding` is the caller's own set of seeding sources: the live run's
    (`run._execute_in`) or the rebuild's (`seeding_sources`). The same question for
    both, so the live and the rebuilt digest of one run agree on the note. Read
    through the sighting key that begins with the run's id."""
    return {row[0] for row in conn.execute(
        "SELECT DISTINCT posting_id, source_id FROM sighting WHERE run_id = ?",
        (run_id,)) if row[1] not in seeding}


def report_for(conn, config, run_id: int) -> dict:
    """Reassemble the report for a run that has already happened."""
    run = conn.execute("SELECT * FROM run WHERE id=?", (run_id,)).fetchone()
    if run is None:
        raise LookupError(f"no run {run_id}")

    weights = (config.settings.get("ranking") or {}).get("weights")
    # Per-rule weight overrides are not stored on a label, so they are read back
    # from the rules as they stand now. See the module docstring.
    overrides = {r["id"]: r.get("weight")
                 for r in ((config.rules or {}).get("rules") or [])
                 if r.get("id") and r.get("weight") is not None}
    postings = conn.execute(
        "SELECT p.*, e.display_name AS employer, e.channel AS channel "
        "FROM posting p JOIN employer e ON e.id = p.employer_id "
        "WHERE p.first_seen_run = ? ORDER BY e.display_name, p.title",
        (run_id,)).fetchall()

    rebuilt: list[dict] = []
    for row in postings:
        labels = _labels_for(conn, row["id"], overrides)
        # The platform that saw it, taken from the sighting rather than guessed: the
        # one of its lowest-id sighting, which the `sighting_posting` index returns
        # in order, with no sort.
        platform = conn.execute(
            "SELECT s.platform FROM sighting g JOIN source s ON s.id = g.source_id "
            "WHERE g.posting_id = ? ORDER BY g.id LIMIT 1", (row["id"],)).fetchone()
        rebuilt.append({
            "posting_id": row["id"],
            "employer": row["employer"],
            "channel": row["channel"],
            "title": row["title"],
            "location": row["location"],
            "url": row["url"],
            "published_at": row["published_at"],
            "labels": [l.__dict__ for l in labels],
            "score": score(labels, weights),
            "platform": platform["platform"] if platform else "unknown",
            "skills": _skills_for(conn, row["id"]),
            "workable": bool(row["workable"]),
            # Stored as one "; "-joined string by run.label_posting, not as JSON.
            # Read back the wrong way this raised on the first real database and
            # parsed happily in a test that had written the row itself.
            "blocked_by": [part for part in
                           (row["blocked_by"] or "").split("; ") if part],
        })

    polls = conn.execute(
        "SELECT sp.source_id AS source_id, e.display_name AS employer, "
        "       s.platform AS platform, "
        "       sp.outcome AS outcome, sp.item_count AS item_count, "
        "       sp.note AS note, sp.error AS error "
        "FROM source_poll sp JOIN source s ON s.id = sp.source_id "
        "JOIN employer e ON e.id = s.employer_id WHERE sp.run_id = ? "
        "ORDER BY e.display_name", (run_id,)).fetchall()

    # Per source, as the run decided it: see the module docstring.
    stored = bool(run["seeding"])
    seeding = seeding_sources(conn, run_id, stored)
    seeded_ids = seeded_postings(conn, run_id, stored)
    seeded = [p for p in rebuilt if p["posting_id"] in seeded_ids]
    established = same_run_established(conn, run_id, seeding)
    for posting in seeded:
        posting["same_run_established"] = posting["posting_id"] in established
    reported = [p for p in rebuilt if p["posting_id"] not in seeded_ids]
    new = [p for p in reported if p["workable"]]
    excluded = [p for p in reported if not p["workable"]]
    new.sort(key=lambda p: (-p["score"], p["employer"], p["title"]))
    reasons: dict[str, int] = {}
    for posting in excluded:
        for reason in posting["blocked_by"]:
            reasons[reason] = reasons.get(reason, 0) + 1

    # A seeding run, whose digest is not sent, as `run._execute_in` decides it after
    # the polls: every source polled was seeding and recorded a posting on this run.
    # A source whose poll failed, or recorded nothing, seeded nothing.
    recorded = {row[0] for row in conn.execute(
        "SELECT DISTINCT source_id FROM sighting WHERE run_id = ?", (run_id,))}
    return {
        "run_id": run_id,
        "seeding": bool(polls) and all(
            p["source_id"] in seeding and p["source_id"] in recorded for p in polls),
        "rebuilt": True,
        "polls": [{"employer": p["employer"], "platform": p["platform"],
                   "outcome": p["outcome"], "count": p["item_count"] or 0,
                   # Without the trace, as the live report carried it.
                   "note": split_trace(p["note"])[0], "error": p["error"],
                   "seeding": p["source_id"] in seeding} for p in polls],
        "new": new,
        "seeded": seeded,
        "excluded": excluded,
        "excluded_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
        # Not recoverable, and said so rather than guessed. See the module docstring.
        "closed": 0,
        "sources": len(polls),
        # Empty on purpose: the not-watched list describes the database as it is now,
        # and the current state (routes, open postings) would be wrong for a past run.
        "unwatched": [],
        # Empty for the same reason: which polled sources the file no longer names is
        # a fact about today's file, not about that run.
        "unlisted": [],
        "no_route": noroute.for_run(conn, run_id),
    }
