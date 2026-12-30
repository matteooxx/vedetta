"""One run: poll every verified source, reconcile, label, and report.

The ordering of events follows docs/data-model.md. Three details are load-bearing
and are commented where they happen:

* a poll always writes a row, so silence cannot be mistaken for "nothing new";
* a posting missing from one source while a sibling source is healthy is a
  **source fault**, not a closure;
* a run on which every source seeded sends nothing; a run with a failed poll is mailed.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime, timezone

from . import boundary, noroute, runlock
from . import places as places_mod
from . import placetree as placetree_mod
from .skills import SkillMatcher
from .adapters import ADAPTERS  # the registry object itself, not a copy
from .adapters.base import AdapterError, normalise, split_trace, with_trace
from .digest import rebuild as rebuild_mod
from .db import source_dict
from .labels.engine import Label, RuleEngine, now_iso, score


def start_run(conn, trigger: str, seeding: bool) -> int:
    stamp = now_iso()
    cur = conn.execute(
        """INSERT INTO run (started_at, trigger, seeding, state, heartbeat_at)
           VALUES (?,?,?,'running',?)""",
        (stamp, trigger, int(seeding), stamp),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id: int, state: str = "finished",
               error: str | None = None) -> None:
    """Close the run row out.

    Always called, including on failure: a run left marked `running` forever is
    indistinguishable from one still working, and the interface would send the reader
    back to watch nothing.
    """
    conn.execute(
        "UPDATE run SET finished_at=?, state=?, error=?, heartbeat_at=? WHERE id=?",
        (now_iso(), state, error, now_iso(), run_id))
    conn.commit()


def verified_sources(conn) -> list[dict]:
    """Only sources a human has confirmed.

    ``verified_on IS NULL`` means never polled. This is the schema enforcing the
    enrolment rule: two independent discovery sources each returned a different
    company than the one asked for, so automatic enrolment is not available.
    """
    rows = conn.execute(
        """SELECT s.*, e.key AS employer_key, e.display_name AS employer_name,
                  e.channel AS channel
           FROM source s JOIN employer e ON e.id = s.employer_id
           WHERE s.enabled = 1 AND e.enabled = 1 AND s.verified_on IS NOT NULL
           ORDER BY e.display_name, s.platform"""
    ).fetchall()
    return [source_dict(r) for r in rows]


GAP_SWITCHED_OFF = "route switched off"
GAP_NEVER_CONFIRMED = "never confirmed"


# What the watchlist file mentions, read the way `config.sync_watchlist` reads it.
# A TEXT column's affinity, as the sync's INSERT applies it to the key and the
# platform: an integer or a real becomes text, anything else is kept as it is.
_AS_TEXT_COLUMN = ("SELECT CASE WHEN typeof(?1) IN ('integer', 'real')"
                   " THEN CAST(?1 AS TEXT) ELSE ?1 END")

# The values the comparison uses: the scalars YAML loads (a bool is an int, a timestamp
# a date). A list, a mapping, a set or any other object is never looked into.
_SCALARS = (str, int, float, date, bytes)


def _comparable(value) -> bool:
    return isinstance(value, _SCALARS)


def _in_file(conn, watchlist) -> tuple[set, set]:
    """The employer keys and the (key, platform, identifier) sources the file names.

    Every entry the sync would write counts, `enabled: false` included: an entry
    switched off is in the file. The sync's own reading, rule for rule: the key is
    `entry.get("key")` and a falsy one is skipped; a source without a platform or an
    identifier is skipped; the identifier is `str(identifier)`. The key and the
    platform are stored as given into TEXT columns, where SQLite turns a number into
    text; here they are turned into text by the same rule, by SQLite, so a key YAML
    read as a number compares with what the sync wrote.

    Scalars only: a key, a platform or an identifier is compared only when it is a
    str, an int (a bool included), a float, a date (a timestamp included) or bytes,
    and the type is tested before anything else touches the value. Anything else - a
    list, a mapping, a set, any other object - is never turned into text, never bound,
    never tested for truth, and mentions nothing: a key that is not a scalar skips its
    whole entry, sources included; a platform or an identifier that is not one skips
    its source. So a container identifier the sync stored, as its text, is not
    mentioned by its own file and is listed: the error falls towards listing.

    Never raises, for any value yaml.safe_load can produce. A run reaches this only
    after the sync accepted the file, but the dashboard reads it unsynced: a shape the
    sync would refuse (not a mapping, an entry that is not one) mentions nothing. Three
    guards keep a scalar from raising, each catching only what says the sync could not
    have stored the value either, which then mentions nothing. The key's and the
    platform's catch what binding raises for a value SQLite cannot bind
    (sqlite3.Error), an integer beyond 64 bits (OverflowError) and a string UTF-8
    cannot encode, such as a lone surrogate (UnicodeEncodeError); a key caught takes
    its entry's sources with it. The identifier's catches str() refusing an integer
    too long to write as text (more than 4300 digits, ValueError). Any other failure
    propagates.
    """
    def stored(value):
        return conn.execute(_AS_TEXT_COLUMN, (value,)).fetchone()[0]

    employers = watchlist.get("employers") if isinstance(watchlist, dict) else None
    keys, sources = set(), set()
    for entry in employers if isinstance(employers, list) else []:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        if not _comparable(key) or not key:
            continue
        try:
            key = stored(key)
        except (sqlite3.Error, OverflowError, UnicodeEncodeError):
            continue    # the sync could not have stored it either
        keys.add(key)
        listed = entry.get("sources")
        for source in listed if isinstance(listed, list) else []:
            if not isinstance(source, dict):
                continue
            platform, identifier = source.get("platform"), source.get("identifier")
            if not _comparable(platform) or not _comparable(identifier):
                continue
            if not platform or not identifier:
                continue
            try:
                text = str(identifier)
            except ValueError:
                continue    # an integer too long to write as text: not storable
            try:
                sources.add((key, stored(platform), text))
            except (sqlite3.Error, OverflowError, UnicodeEncodeError):
                continue
    return keys, sources


MISSING_EMPLOYER = "employer"
MISSING_SOURCE = "source"


def unlisted(conn, watchlist) -> list[dict]:
    """Polled sources the watchlist file no longer mentions. Reported, never acted on.

    The sync only inserts and updates: deleting an entry from the file leaves its
    rows enabled and verified, so they are still polled. Each row of the polling
    selection (`verified_sources`, whose rule this shares by calling it) that the
    file does not name is returned with `missing`: "employer" when the employer's key
    is not in the file, "source" when the employer is and this source is not.
    Sorted by employer name (ignoring case), platform, identifier. Writes nothing.
    """
    keys, sources = _in_file(conn, watchlist)
    out = []
    for source in verified_sources(conn):
        employer = source["employer_key"]
        if (employer, source["platform"], source["identifier"]) in sources:
            continue
        out.append({
            "source_id": source["id"], "employer_key": employer,
            "employer_name": source["employer_name"],
            "platform": source["platform"], "identifier": source["identifier"],
            "missing": MISSING_SOURCE if employer in keys else MISSING_EMPLOYER,
        })
    out.sort(key=lambda r: (str(r["employer_name"]).lower(), str(r["platform"]),
                            str(r["identifier"])))
    return out


GAP_NOT_IN_FILE = ", not in the watchlist file"


def unwatched(conn, watchlist=None) -> list[dict]:
    """Employers with no usable route.

    Reported in the digest. An employer we cannot watch must appear as 'unwatched',
    never as 'nothing new'.

    Each row says what the gap leaves behind, without changing any count: its
    ``open_postings`` (``closed_run IS NULL``, exactly as every other view counts
    them), ``last_seen`` (the date the newest run to have seen one of them started,
    None if there are none), ``last_polled`` (the date of the latest poll of any of
    its sources, None if none was ever polled) and ``gap``: "route switched off" when
    a source is verified but disabled, "never confirmed" otherwise. One query.

    Given the watchlist, an employer whose key the file does not mention has
    ", not in the watchlist file" added to its gap (`_in_file`). Without it - the
    API's call - the rows are exactly as they were.
    """
    rows = conn.execute(
        """SELECT e.key AS key, e.display_name, e.careers_url,
                  (SELECT count(*) FROM posting p
                    WHERE p.employer_id = e.id AND p.closed_run IS NULL)
                    AS open_postings,
                  (SELECT substr(r.started_at, 1, 10) FROM run r
                    WHERE r.id = (SELECT max(p.last_seen_run) FROM posting p
                                   WHERE p.employer_id = e.id
                                     AND p.closed_run IS NULL)) AS last_seen,
                  (SELECT substr(max(r.started_at), 1, 10)
                     FROM source_poll sp
                     JOIN source s ON s.id = sp.source_id
                     JOIN run r ON r.id = sp.run_id
                    WHERE s.employer_id = e.id) AS last_polled,
                  EXISTS (SELECT 1 FROM source s
                           WHERE s.employer_id = e.id AND s.enabled = 0
                             AND s.verified_on IS NOT NULL) AS switched_off
           FROM employer e
           WHERE e.enabled = 1
             AND NOT EXISTS (
               SELECT 1 FROM source s
               WHERE s.employer_id = e.id AND s.enabled = 1
                 AND s.verified_on IS NOT NULL)
           ORDER BY e.display_name"""
    ).fetchall()
    keys = _in_file(conn, watchlist)[0] if watchlist is not None else None
    out = []
    for r in rows:
        d = dict(r)
        d["gap"] = GAP_SWITCHED_OFF if d.pop("switched_off") else GAP_NEVER_CONFIRMED
        if keys is not None and d["key"] not in keys:
            d["gap"] += GAP_NOT_IN_FILE
        out.append(d)
    return out


# A source is silent once its last SILENT_AFTER polls hold no `ok` and no `partial`
# (D27: a short answer is an answer; a board read over many days is not silent).
# Measured read-only on production on 2026-12-07: three sources on one platform had
# gone 24 consecutive runs without an `ok`; the nearest below them had gone 6, and had
# answered six runs earlier. Every threshold was then measured, 1 through 25: 5 and 6
# take that nearest one too, every threshold from 7 to 24 takes exactly the three, and
# 25 takes none. 10 sits well inside both edges, and at one scheduled run a day it is
# ten days.
#
# The first write of this comment said "8 to 24", because 7 had never been measured -
# the thresholds tried were 5, 8, 10, 15, 20: off by one, the narrow way.
SILENT_AFTER = 10


def silent_sources(conn, threshold: int = SILENT_AFTER) -> list[dict]:
    """Eligible sources whose last `threshold` polls hold no `ok` and no `partial`.

    For each: how many consecutive runs, newest first, it has gone without either,
    the last run that did return one (`last_ok_run`, None if none ever did), and
    the most recent reason recorded in that stretch. An `empty` poll does not
    break the count, as before: it is counted with the errors.

    This measures SILENCE, not its cause. Refused, switched off, moved and broken all
    look the same from here, so nothing that prints this may name a cause: it says for
    how many runs and shows the last reason on record, and the reader diagnoses.

    It changes nothing either. The source stays in `verified_sources` and is polled
    every run - that is how its return is noticed - and `close_missing` is not
    consulted: a source that has not answered is no evidence that its postings closed.

    The gap this leaves open, on purpose: `facets`, `insights` and the dashboard count
    a posting as open on `closed_run IS NULL` alone, so a silent source's postings
    stay shown as open while it is silent - D15's hole (there for a disabled
    source); closing it is a separate decision. A disabled route is now handled by
    the no-route rule (ADR-0022, `noroute`); a silent one still is not.
    """
    silent = []
    for source in verified_sources(conn):
        # The cursor, not fetchall: the scan stops at the first answer, so a source
        # that answered last run costs one row instead of its whole history. Measured
        # at 35 sources: 0.7-1.6 s at 3650 runs read whole, under 3 ms this way. The
        # cursor is closed explicitly so no statement is left open behind the loop.
        polls = conn.execute(
            "SELECT run_id, outcome, error, note FROM source_poll "
            "WHERE source_id=? ORDER BY run_id DESC", (source["id"],))
        runs, last_ok, reason = 0, None, None
        try:
            for poll in polls:
                if poll["outcome"] in ("ok", "partial"):
                    last_ok = poll["run_id"]
                    break
                runs += 1
                if reason is None and poll["error"]:
                    reason = poll
        finally:
            polls.close()
        if runs >= threshold:
            silent.append({
                "source_id": source["id"],
                "employer": source["employer_name"],
                "platform": source["platform"],
                "runs": runs,
                "last_ok_run": last_ok,
                "error": reason["error"] if reason else None,
                "note": reason["note"] if reason else None,
            })
    return silent


# What is at stake behind one silent source, asked per employer. Counted in `posting`
# alone, which carries the employer: no join to `sighting` or `label`, each of which
# holds several rows per posting and would count one posting several times.
_SILENT_STAKES = """SELECT e.key AS employer_key,
  (SELECT count(*) FROM posting p
    WHERE p.employer_id = s.employer_id AND {unseen}) AS open_unseen,
  (SELECT count(*) FROM posting p
    WHERE p.employer_id = s.employer_id AND p.workable = 1 AND {unseen})
    AS workable_unseen,
  EXISTS (SELECT 1 FROM source o
    WHERE o.employer_id = s.employer_id AND o.id != s.id
      AND o.enabled = 1 AND o.verified_on IS NOT NULL) AS other_source
FROM source s JOIN employer e ON e.id = s.employer_id
WHERE s.id = ?"""


def silent_stakes(conn, rows: list[dict]) -> list[dict]:
    """The rows of `silent_sources`, each copied with what is at stake behind it.

    Four keys are added: `employer_key`, for the dashboard's link; `open_unseen`, the
    employer's open postings no run has seen for `SILENT_AFTER` runs or more, by the
    one rule of `facets.unseen_clause`; `workable_unseen`, the same with
    `workable = 1`; and `other_source`, whether the employer has another enabled,
    verified source. That last one decides what switching this source off does: with
    one, the employer keeps a route and the no-route rule (ADR-0022) does not apply.

    The counts are per employer, not per source: `posting` has no source. Two silent
    sources of one employer each carry the same, whole-employer counts.

    The rows given are not changed, and nothing is written: on an exception the caller
    still holds `silent_sources`' rows exactly as they were.
    """
    # Here, not at the top: `facets` imports this module.
    from .facets import unseen_clause
    clause, values = unseen_clause()
    query = _SILENT_STAKES.format(unseen=clause)
    out = []
    for row in rows:
        found = conn.execute(query, [*values, *values, row["source_id"]]).fetchone()
        out.append({**row,
                    "employer_key": found["employer_key"],
                    "open_unseen": found["open_unseen"],
                    "workable_unseen": found["workable_unseen"],
                    "other_source": bool(found["other_source"])})
    return out


def known_keys(conn, source_id: int) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT DISTINCT platform_key FROM sighting WHERE source_id=?", (source_id,))}


def open_keys(conn, source_id: int) -> set[str]:
    """The subset of `known_keys` with at least one sighting whose posting is open.

    EXISTS rather than a join: a posting has many sightings, and one key may have been
    sighted under more than one posting; a key counts as open if ANY of them is. That
    errs the safe way: a key counted open that is not can only keep a poll partial."""
    return {r[0] for r in conn.execute(
        """SELECT DISTINCT s.platform_key FROM sighting s
           WHERE s.source_id=? AND EXISTS (
             SELECT 1 FROM posting p WHERE p.id = s.posting_id AND p.closed_run IS NULL)""",
        (source_id,))}


def poll(conn, run_id: int, source: dict, seeding: bool = False,
         reporter=None, recorder=None) -> tuple[str, list, str | None]:
    """Poll one source. Returns (outcome, items, note).

    The note is the third element rather than a side effect because the digest has to
    print it: a shortfall recorded only in the database is a shortfall nobody reads.

    `recorder` (`adapters.capture.Recorder`, `vedetta run --record`) records every
    exchange of this poll and writes one capture file once the outcome is known.
    None - every caller but that one - changes nothing.
    """
    platform = source["platform"]
    adapter_cls = ADAPTERS.get(platform)
    if adapter_cls is None:
        # Worth spelling out: this is a deployment fact, not a fault at the
        # employer's end, and the two look identical in a list of errors. It
        # happened for real - the interface kept running an older image after new
        # adapters were built, so its Run Now reported fifteen "errors" that were
        # nothing of the kind.
        _record_poll(
            conn, run_id, source["id"], "error", None, None, 0,
            f"this build has no adapter for '{platform}' - the source is fine, the "
            f"running image is out of date (built with: "
            f"{', '.join(sorted(ADAPTERS))})")
        return "error", [], None

    started = time.monotonic()
    # Built BEFORE the try, so the `except` branches below can read what it wrote
    # down; constructing one does no I/O. Each request it sends refreshes the run lock.
    adapter = adapter_cls()
    adapter.on_request = runlock.tick
    keys = None
    # What the adapter returned, set only once fetch has returned: in the `except`
    # below it tells a refusal by the guard from a failure of the adapter itself.
    fetched = None
    budget = None if seeding else 150
    if recorder is not None:
        transport = recorder.attach(adapter)
        captured_on = date.today().isoformat()
    try:
        # Every adapter takes the same two arguments; those whose listing already
        # carries everything ignore them. No detail budget on a first pass: the whole
        # board has to be recorded once, or its remainder would arrive as "new"
        # tomorrow and be mailed as news when it is in fact history.
        on_progress = None
        if reporter is not None:
            employer = source["employer_name"]

            def on_progress(done, total=None, what="postings"):
                reporter.progress(employer, done, total, what)

        keys = known_keys(conn, source["id"])
        adapter.open_keys = open_keys(conn, source["id"])
        items = adapter.fetch(
            source,
            known_keys=keys,
            detail_budget=budget,
            progress=on_progress,
        )
        fetched = items
        # What may reach reconcile (`boundary.py`): a key that no longer identifies
        # one opening, or a poll none of whose items can be placed, raises here and
        # is recorded below as an `error` poll, with nothing recorded or closed.
        # A poll it lets through may still carry its notes, and its `partial`.
        # R4 reads this source's history, once, only if R1 and R2 let the poll by.
        verdict = boundary.check(
            items, keys,
            history=lambda: boundary.read_history(conn, source["id"]))
    except AdapterError as exc:
        # The notes go in HERE too, and that is the point of this branch's existence
        # being spelled out at all. They used to be recorded only on the way out of a
        # successful poll, so everything the adapter had written down was discarded in
        # exactly the case a reader would want it: the poll that failed. On
        # 18 November 2026 four Workday tenants answered 429 for two days, and the
        # record kept `error / 429 / HTTP 429` while throwing away the adapter's own
        # account of it - whether a Retry-After was offered, whether it was asked
        # again, which adverts were refused. A failure with its explanation removed is
        # the silent-drop failure wearing a different hat.
        _record_poll(conn, run_id, source["id"], "error", exc.http_status, None,
                     int((time.monotonic() - started) * 1000), str(exc),
                     with_trace("; ".join(adapter.notes) or None,
                                getattr(adapter, "trace", None)))
        _set_health(conn, source["id"], "error")
        if recorder is not None:
            if fetched is not None:
                # The guard refused, not the adapter: the capture keeps the adapter's
                # own output, so a later repair can be proven on it by replay, and
                # the refusal beside it.
                recorder.write(run_id, source, keys, budget, captured_on, transport,
                               fetched, adapter, None, refused=exc)
            else:
                recorder.write(run_id, source, keys, budget, captured_on, transport,
                               None, adapter, exc)
        # The note is RETURNED as well as recorded, because the digest is built from
        # what this function returns, not from the table. Returning None here is how
        # the reader came to see "FAILED Example Oak (workday)" with no reason
        # under it for two days while the adapter had written down exactly what
        # happened.
        return "error", [], "; ".join(adapter.notes) or None
    except Exception as exc:  # unexpected: still recorded, never swallowed
        _record_poll(conn, run_id, source["id"], "error", None, None,
                     int((time.monotonic() - started) * 1000),
                     f"{type(exc).__name__}: {exc}",
                     with_trace("; ".join(adapter.notes) or None,
                                getattr(adapter, "trace", None)))
        _set_health(conn, source["id"], "error")
        if recorder is not None:
            recorder.write(run_id, source, keys, budget, captured_on, transport,
                           None, adapter, exc)
        return "error", [], "; ".join(adapter.notes) or None

    duration = int((time.monotonic() - started) * 1000)
    # `partial` sits between ok and error: the platform answered and the postings are
    # usable, but the listing was demonstrably incomplete. Both halves of that matter.
    # It is not an error, because a failure notice that is usually nothing teaches the
    # reader to skip failure notices. It is not ok either, because close_missing must
    # not retire a posting that may be absent only because the listing was short.
    note = "; ".join([*adapter.notes, *verdict.notes]) or None
    # `partial` turns on whether the listing can be trusted to be the whole board,
    # not on whether the adapter had something to say: a complete listing with a note
    # is still `ok`, as partial would stop it closing for a note that recurs. It is
    # read before `empty`: no items from a listing the adapter itself calls incomplete
    # (a Workday board declaring 2 and serving none) is short, not empty (D27 review).
    if adapter.incomplete or verdict.partial:
        outcome = "partial"
    elif not items:
        outcome = "empty"
    else:
        outcome = "ok"
    # The adapter's trace (`Adapter.trace`) is stored with the note and returned with
    # nothing: what is returned is what the digest and the progress lines print.
    _record_poll(conn, run_id, source["id"], outcome, 200, len(items), duration,
                 None, note=with_trace(note, getattr(adapter, "trace", None)))
    _set_health(conn, source["id"], outcome)
    if recorder is not None:
        recorder.write(run_id, source, keys, budget, captured_on, transport,
                       items, adapter, None)
    if note and reporter is not None:
        reporter.note(f"{source['employer_name']}: {note}")
    return outcome, items, note


def _record_poll(conn, run_id, source_id, outcome, status, count, duration, error,
                 note=None):
    conn.execute(
        """INSERT INTO source_poll (run_id, source_id, outcome, http_status,
                item_count, duration_ms, error, note)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(run_id, source_id) DO UPDATE SET
             outcome=excluded.outcome, http_status=excluded.http_status,
             item_count=excluded.item_count, duration_ms=excluded.duration_ms,
             error=excluded.error, note=excluded.note""",
        (run_id, source_id, outcome, status, count, duration, error, note),
    )
    conn.commit()


def _set_health(conn, source_id, health):
    conn.execute("UPDATE source SET health=? WHERE id=?", (health, source_id))
    conn.commit()


def reconcile(conn, run_id: int, source: dict, item) -> tuple[int, bool]:
    """Return (posting_id, is_new).

    Rules in strength order, per the data model. Rule 3 -- a similar but not
    identical title -- deliberately creates a second posting flagged as a suspected
    duplicate instead of merging: a duplicate costs a glance, a wrong merge hides a
    posting.
    """
    employer_id = source["employer_id"]

    # 1. same source, same platform key
    row = conn.execute(
        """SELECT posting_id FROM sighting
           WHERE source_id=? AND platform_key=? ORDER BY id DESC LIMIT 1""",
        (source["id"], item.platform_key),
    ).fetchone()
    if row:
        posting_id = row[0]
        conn.execute("UPDATE posting SET last_seen_run=?, closed_run=NULL WHERE id=?",
                     (run_id, posting_id))
        return posting_id, False

    # Neither of the two returns below is silent: the caller notes every item that
    # comes back without a posting on the poll, saying which of the two it was.
    if item.resighting:
        # Declared "still there, not re-read" - but rule 1 found no record of the key.
        # known_keys comes from this same table, so this is an adapter fault. There
        # is no payload to create a posting from.
        return None, False

    if not item.title:
        # A posting the platform served without a title. It cannot be created, and
        # it is NOT a re-sighting: an empty title used to mean that, implicitly, and
        # a real new opening disappeared here without a trace.
        return None, False

    title_norm = normalise(item.title)
    location_norm = normalise(item.location)

    # 2. another route to the same employer, identical normalised title and location
    row = conn.execute(
        """SELECT id FROM posting
           WHERE employer_id=? AND title_norm=? AND location_norm=? AND dup_of IS NULL
           ORDER BY id LIMIT 1""",
        (employer_id, title_norm, location_norm),
    ).fetchone()
    if row:
        posting_id = row[0]
        conn.execute("UPDATE posting SET last_seen_run=?, closed_run=NULL WHERE id=?",
                     (run_id, posting_id))
        return posting_id, False

    # 3. same title, different location -> keep both, flag the newcomer
    dup_of = None
    row = conn.execute(
        """SELECT id FROM posting
           WHERE employer_id=? AND title_norm=? AND dup_of IS NULL ORDER BY id LIMIT 1""",
        (employer_id, title_norm),
    ).fetchone()
    if row:
        dup_of = row[0]

    # raw is stored whole. It used to be sliced to 200,000 characters after
    # json.dumps, so an oversized payload was cut wherever that character fell,
    # usually inside a value: bounded text that is not JSON, which no reader could
    # tell apart from a whole payload. Now raw is readable JSON or absent; "{}" means
    # the adapter had nothing, and a cut cell can only predate this change.
    # The bound was removed, not lowered: an unbounded cell was judged better than a
    # payload silently damaged. The price is that nothing caps this column - no note,
    # no count, no check - and its growth shows only as a larger database, which
    # nothing reports. Measured read-only on production after run 78, 2026-11-29: all
    # of posting.raw was 93.1 MiB of characters across 18,997 postings, about 89% of
    # it Greenhouse, whose payload repeats the advert body posting_text already
    # stores whole and unbounded; the largest cell was 50,515 characters, so no cut
    # cell existed there. Same rule as the posting_text insert in execute_in: a
    # stored text shorter than the one read would be judged differently.
    cur = conn.execute(
        """INSERT INTO posting (employer_id, title, title_norm, location, location_norm,
                url, published_at, first_seen_run, last_seen_run, dup_of, raw)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (employer_id, item.title, title_norm, item.location, location_norm, item.url,
         item.published_at, run_id, run_id, dup_of,
         json.dumps(item.raw, ensure_ascii=False)),
    )
    return cur.lastrowid, True


def record_sighting(conn, run_id, source, posting_id, item):
    digest = item.content_hash()
    if item.resighting:
        # A minimal re-sighting: three adapters emit these for keys they already
        # know, without re-reading the posting. Hashing the empty payload would make
        # every one of them look edited the moment edit detection exists, so the
        # previous hash is carried forward instead.
        previous = conn.execute(
            """SELECT content_hash FROM sighting
               WHERE source_id=? AND platform_key=? ORDER BY id DESC LIMIT 1""",
            (source["id"], item.platform_key)).fetchone()
        if previous:
            digest = previous[0]
    conn.execute(
        """INSERT OR IGNORE INTO sighting (run_id, source_id, posting_id, platform_key, content_hash)
           VALUES (?,?,?,?,?)""",
        (run_id, source["id"], posting_id, item.platform_key, digest),
    )


def label_posting(conn, engine: RuleEngine, posting_id: int, text: str,
                  title: str | None = None, profile=None,
                  location: str | None = None, matcher=None,
                  employer: str | None = None, kept: list = ()) -> list:
    """Regex rules plus the profile's structured labels.

    Two independent labellers over the same posting, each carrying its own
    `produced_by`. Neither overrules the other: they accumulate as evidence.

    `kept` are rule labels relabel carries over from a body it no longer has (rule B
    in `relabel`, whose `engine` then judges only the `field: title` rules). They
    join before `track_label` and `blocked_by`, so a cluster or a gate found only in
    that body still counts; a rule the text here reproduced is not carried twice.
    Order follows `engine.rules`, as at first sight, because `blocked_by` is written
    in label order.
    """
    labels = engine.apply(text, title=title)
    if kept:
        found = {l.rule_id for l in labels}
        order: dict = {}
        for position, rule in enumerate(engine.rules):
            order.setdefault(rule.get("id"), position)
        labels = sorted(labels + [l for l in kept if l.rule_id not in found],
                        key=lambda l: order.get(l.rule_id, len(order)))
    if profile is not None and profile.configured:
        labels = labels + profile.labels_for(title, location)
        track = profile.track_label(labels)
        if track is not None:
            labels = labels + [track]
    stamp = now_iso()
    for label in labels:
        conn.execute(
            """INSERT OR IGNORE INTO label (posting_id, rule_id, kind, severity, value,
                    explain, produced_by, confidence, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (posting_id, label.rule_id, label.kind, label.severity, label.value,
             label.explain, label.produced_by, label.confidence, stamp),
        )
    if any(l.kind == "pipeline" for l in labels):
        conn.execute("UPDATE posting SET is_pipeline=1 WHERE id=?", (posting_id,))

    # Which technologies the posting names, split by whether the reader claims them.
    # A difference, never a score: whether a gap matters is a judgement about the
    # reader's own experience and the program has no business guessing at it.
    if matcher is not None and matcher.configured:
        comparison = matcher.compare(text, employer=employer)
        conn.execute("DELETE FROM posting_skill WHERE posting_id=?", (posting_id,))
        for term in comparison["matched"]:
            conn.execute("INSERT OR IGNORE INTO posting_skill (posting_id, term, have) "
                         "VALUES (?,?,1)", (posting_id, term))
        for term in comparison["missing"]:
            conn.execute("INSERT OR IGNORE INTO posting_skill (posting_id, term, have) "
                         "VALUES (?,?,0)", (posting_id, term))

    # Normalised places, so the location can be filtered on rather than only read.
    found, is_remote, is_hybrid = places_mod.extract(location)
    conn.execute("DELETE FROM posting_place WHERE posting_id=?", (posting_id,))
    for place in found:
        conn.execute("INSERT OR IGNORE INTO posting_place (posting_id, place) VALUES (?,?)",
                     (posting_id, place))
    conn.execute("UPDATE posting SET is_remote=?, is_hybrid=? WHERE id=?",
                 (int(is_remote), int(is_hybrid), posting_id))

    # Workability is recorded, not enforced. The posting stays in the database and
    # in the UI; it is folded out of the default view behind a visible count.
    if profile is not None and profile.configured:
        blocking = profile.blocked_by(labels)
        conn.execute(
            "UPDATE posting SET workable=?, blocked_by=? WHERE id=?",
            (0 if blocking else 1,
             "; ".join(l.explain for l in blocking) or None,
             posting_id))
    return labels


def close_missing(conn, run_id: int) -> int:
    """Mark postings closed -- but only where every route for that employer is healthy.

    A posting absent from one source while a sibling source still returns data is a
    source fault, not a closure. That distinction is the whole point of polling more
    than one route (ADR-0012), so it is enforced here rather than assumed.

    `partial` counts as unhealthy here, exactly like `error`. A listing that came
    back short is the one case where a posting can be absent and still open, and the
    shortfall gives no way to tell which posting it was. Closing on it would retire
    an opening that is still live - the expensive direction to be wrong in.
    """
    healthy_employers = [r[0] for r in conn.execute(
        """SELECT DISTINCT s.employer_id
           FROM source s JOIN source_poll p ON p.source_id = s.id AND p.run_id = ?
           WHERE s.verified_on IS NOT NULL
           GROUP BY s.employer_id
           HAVING sum(CASE WHEN p.outcome IN ('error','partial')
                           THEN 1 ELSE 0 END) = 0
              AND sum(CASE WHEN p.outcome = 'ok' THEN 1 ELSE 0 END) > 0""",
        (run_id,),
    ).fetchall()]
    if not healthy_employers:
        return 0
    marks = ",".join("?" * len(healthy_employers))
    cur = conn.execute(
        f"""UPDATE posting SET closed_run=?
            WHERE closed_run IS NULL AND last_seen_run < ? AND employer_id IN ({marks})""",
        (run_id, run_id, *healthy_employers),
    )
    conn.commit()
    return cur.rowcount


def is_seeding_source(conn, source_id: int) -> bool:
    """True when this source has never been polled successfully before.

    Seeding is per SOURCE, not per run. The first version keyed it off whether a
    digest had ever been sent, which meant a --stdout run never left seeding mode and,
    worse, a persistent mail failure would have kept every future run silent.

    Per-source is also the correct granularity for the actual requirement: adding one
    employer to the watchlist must not produce an email with that employer's entire
    back catalogue in it, while the employers already being watched carry on normally.
    """
    row = conn.execute(
        "SELECT 1 FROM sighting WHERE source_id=? LIMIT 1", (source_id,)
    ).fetchone()
    return row is None


def execute(conn, config, trigger: str = "manual", force_seed: bool = False,
            reporter=None, recorder=None) -> dict:
    """Create a run row and carry it out."""
    sources = verified_sources(conn)
    seeding_sources = {s["id"] for s in sources
                       if force_seed or is_seeding_source(conn, s["id"])}
    seeding = bool(sources) and len(seeding_sources) == len(sources)
    run_id = start_run(conn, trigger, seeding)
    return execute_in(conn, config, run_id, reporter=reporter,
                      force_seed=force_seed, recorder=recorder)


def _execute_in(conn, config, run_id: int, reporter=None,
                force_seed: bool = False, finish: bool = True,
                recorder=None) -> dict:
    """Carry out a run whose row already exists (`execute_in`, below).

    Split out because the interface creates the run row first, in the request, so it
    can redirect the reader to a progress page before the work starts. Without that
    the page could not name the run it was supposed to be watching.

    `finish=False` leaves the run marked running for the caller to close. The
    interface uses it because composing and queueing the digest is part of the run:
    marked finished a moment too early, the progress page stops refreshing just
    before the digest appears, and the reader is told nothing about where it went.
    """
    sources = verified_sources(conn)
    seeding_sources = {s["id"] for s in sources
                       if force_seed or is_seeding_source(conn, s["id"])}
    # What the stored column means: every source was seeding when the run started,
    # so every posting first seen on this run came from a seeding source. A later
    # rebuild (`digest --run`) and the digest states (`digest --list`) read it beside
    # each source's sightings (`digest/rebuild.py`); it is not rewritten after the
    # polls. Whether the digest is sent is decided after them, in `report["seeding"]`.
    seeding = bool(sources) and len(seeding_sources) == len(sources)
    conn.execute("UPDATE run SET seeding=? WHERE id=?", (int(seeding), run_id))
    conn.commit()
    rule_failed = None
    try:
        on = noroute.switched_on(config)       # no_route.enabled (ADR-0022)
        restored = noroute.restore(conn, run_id, everything=not on)
    except Exception as exc:  # no-route restore: LockLost is a BaseException and passes
        conn.rollback()  # undo the restore's begun work
        on, restored, rule_failed = False, [], exc
    recorded: set[int] = set()      # the sources that recorded a posting on this run

    engine = RuleEngine(config.rules)
    profile = config.profile
    matcher = SkillMatcher(config.profile_doc)

    report = {
        "run_id": run_id, "seeding": seeding, "polls": [], "new": [],
        "seeded": [], "excluded": [], "excluded_reasons": {},
        "closed": 0, "sources": len(sources),
        "unwatched": unwatched(conn, config.watchlist),
        # Before any poll and unguarded: a failure here stops the run loudly, before
        # anything is recorded, where a guard would show a broken check as an empty
        # list. Read-only either way.
        "unlisted": unlisted(conn, config.watchlist),
        "watchlist_file": config.sources_used.get("watchlist"),
    }

    for index, source in enumerate(sources, 1):
        if reporter is not None:
            reporter.source(source["employer_name"], source["platform"],
                            index, len(sources))
        outcome, items, note = poll(conn, run_id, source,
                                    seeding=source["id"] in seeding_sources,
                                    reporter=reporter, recorder=recorder)
        report["polls"].append({
            "employer": source["employer_name"], "platform": source["platform"],
            "outcome": outcome, "count": len(items), "note": note,
            "seeding": source["id"] in seeding_sources,
            # The digest matches this poll to `silent_sources` on the id. Not on the
            # name: an employer can have two sources on one platform, and matching on
            # name and platform would move a source failing for the first time out of
            # FAILED along with its silent sibling.
            "source_id": source["id"],
        })
        if outcome == "error":
            # Read back the one field `poll` records but does not return. A 429
            # explains itself through the note; a dropped connection has no note at
            # all, and without this the digest prints "FAILED Cantiere (sitemap)" over
            # nothing while the row beside it says `sitemap unreachable: ConnectError`.
            # Worse, the line above it now says "the reasons are under SOURCE HEALTH" -
            # a promise the section would not keep.
            #
            # Read back rather than returned because `poll` returns a 3-tuple that six
            # call sites unpack, and widening it to carry one string the table already
            # holds would be churn for its own sake.
            riga = conn.execute(
                "SELECT error FROM source_poll WHERE run_id=? AND source_id=?",
                (run_id, source["id"])).fetchone()
            if riga is not None and riga[0]:
                report["polls"][-1]["error"] = riga[0]
        untitled: list[str] = []
        unknown: list[str] = []
        for item in items:
            posting_id, is_new = reconcile(conn, run_id, source, item)
            if posting_id is None:
                (unknown if item.resighting else untitled).append(item.platform_key)
                continue
            record_sighting(conn, run_id, source, posting_id, item)
            recorded.add(source["id"])
            if is_new:
                # The one text this posting is judged on: what the engine and the
                # skill line read below, and what is stored for every later relabel.
                # Without a text from the adapter the title is read as the body, and
                # stored as such, so a relabel reads what first sight read.
                text, origin = ((item.text, "first-sight") if item.text
                                else (item.title, "title-fallback"))
                # Whole: a stored text shorter than the one read would be judged
                # differently. REPLACE only matters if a posting id is ever reused.
                conn.execute(
                    "INSERT OR REPLACE INTO posting_text (posting_id, text, origin, "
                    "stored_at) VALUES (?,?,?,?)", (posting_id, text, origin, now_iso()))
                labels = label_posting(conn, engine, posting_id,
                                       text, title=item.title,
                                       profile=profile, location=item.location,
                                       matcher=matcher,
                                       employer=source["employer_name"])
                # A posting from a source being seeded is recorded and labelled, but
                # kept out of the digest: it is history, not news.
                bucket = "seeded" if source["id"] in seeding_sources else "new"
                blocking = (profile.blocked_by(labels)
                            if profile is not None and profile.configured else [])
                report[bucket].append({
                    "posting_id": posting_id,
                    "employer": source["employer_name"],
                    "channel": source["channel"],
                    "title": item.title,
                    "location": item.location,
                    "url": item.url,
                    "published_at": item.published_at,
                    "labels": [l.__dict__ for l in labels],
                    "score": score(labels, (config.settings.get("ranking") or {}).get("weights")),
                    "platform": source["platform"],
                    "skills": _skill_line(matcher, text, source["employer_name"]),
                    "workable": not blocking,
                    "blocked_by": [l.explain for l in blocking],
                })
        unplaced = _unplaced_note(untitled, unknown)
        if unplaced:
            # On the poll's own note, where the dashboard, the digest and a rebuilt
            # digest all read it. The outcome stays as it was: nothing was recorded
            # for these keys, so there is nothing close_missing could wrongly retire,
            # while `partial` would stop this employer closing anything at all.
            note = "; ".join(part for part in (note, unplaced) if part)
            # Before the stored trace, which stays last and out of the digest.
            _mailed, trace = split_trace(conn.execute(
                "SELECT note FROM source_poll WHERE run_id=? AND source_id=?",
                (run_id, source["id"])).fetchone()[0])
            conn.execute("UPDATE source_poll SET note=? WHERE run_id=? AND source_id=?",
                         (with_trace(note, trace), run_id, source["id"]))
            report["polls"][-1]["note"] = note
            if reporter is not None:
                reporter.note(f"{source['employer_name']}: {unplaced}")
        conn.commit()

    # Only the decision to send is settled here; the stored `run.seeding` keeps the
    # meaning it was given before the polls. The digest is not sent only when EVERY
    # source recorded its postings silently, so it is decided from what the polls did,
    # not from what the sources were. Decided before, a source whose first poll failed
    # counted as seeded: a new installation whose every first poll failed sent nothing
    # every day and told nobody, because a failed poll records nothing and the source
    # stays seeding for ever. A source that recorded nothing (an error, an empty board,
    # a listing with no usable item) has seeded nothing: the digest goes out and SOURCE
    # HEALTH says why. The postings of the sources that did seed stay under `seeded`.
    report["seeding"] = bool(sources) and all(
        s["id"] in seeding_sources and s["id"] in recorded for s in sources)

    # After the polls, not in the report literal above: read there, it would miss this
    # run's own poll, so a source on its tenth run without an `ok` or a `partial`
    # would still print as FAILED, and one that answered today would stay silent.
    report["silent"] = silent_sources(conn)
    report["closed"] = close_missing(conn, run_id)
    if rule_failed is not None:
        report["no_route"] = noroute.failed("restore", rule_failed, [])
    else:
        try:
            report["no_route"] = noroute.close_out(
                conn, run_id, restored, act=on,
                defer=report["seeding"] and not report["new"])
        except Exception as exc:  # no-route end: LockLost is a BaseException and passes
            conn.rollback()  # undo the end step's begun work
            report["no_route"] = noroute.failed("end", exc, restored)
    if reporter is not None and report["no_route"]["state"] == "failed":
        reporter.note(f"no-route rule failed at the {report['no_route']['failed_step']} step")
    # The location tree, rebuilt from the places this run has just written. It lives
    # beside them so the filter can never offer a hierarchy over places that are gone.
    placetree_mod.rebuild(conn)
    # The digest's same-run note on each seeded posting (D46), asked the way a rebuild
    # asks it. Guarded because the postings are recorded and committed by now: an
    # exception here would abort the run before its digest is queued, for the sake of
    # a note. A SELECT, so there is nothing of its own to roll back.
    try:
        established = rebuild_mod.same_run_established(conn, run_id, seeding_sources)
        for posting in report["seeded"]:
            posting["same_run_established"] = posting["posting_id"] in established
    except Exception as exc:  # the same-run note: LockLost is a BaseException and passes
        for posting in report["seeded"]:
            posting["same_run_established"] = False
        if reporter is not None:
            reporter.note(f"same-run note not computed, no seeded posting marked: {exc}")
    # What is at stake behind each SILENT entry. Guarded for the same reason as the
    # note above: the polls are committed, and a failure here must not cost the
    # digest. On one, `report["silent"]` keeps its rows as they were and the entries
    # print without counts. Only SELECTs, so nothing to roll back.
    try:
        report["silent"] = silent_stakes(conn, report["silent"])
    except Exception as exc:  # the silent stakes: LockLost is a BaseException and passes
        if reporter is not None:
            reporter.note(f"silent stakes not computed, SILENT entries carry no counts: {exc}")
    report["new"].sort(key=lambda p: (-p["score"], p["employer"], p["title"]))
    # Split for the digest. Both halves are reported; only the prominence differs.
    report["excluded"] = [p for p in report["new"] if not p.get("workable", True)]
    report["new"] = [p for p in report["new"] if p.get("workable", True)]
    reasons: dict[str, int] = {}
    for posting in report["excluded"]:
        for reason in posting["blocked_by"]:
            reasons[reason] = reasons.get(reason, 0) + 1
    report["excluded_reasons"] = dict(sorted(reasons.items(), key=lambda kv: -kv[1]))

    if reporter is not None:
        reporter.note(f"{len(report['new'])} new, {len(report['excluded'])} excluded, "
                      f"{len(report['seeded'])} seeded")
    if finish:
        finish_run(conn, run_id, "finished")
    return report


def _unplaced_note(untitled: list[str], unknown: list[str]) -> str | None:
    """Say what `reconcile` could not place, and which of the two cases it was.

    The distinction is the diagnosis: an untitled posting is the platform's doing, a
    re-sighting of a key with no record is the adapter's. Keys beyond the first ten
    are counted rather than listed, so one broken adapter cannot bury the digest.
    """
    def keys(found: list[str]) -> str:
        shown = ", ".join(found[:10])
        return shown + (f" and {len(found) - 10} more" if len(found) > 10 else "")

    parts = []
    if untitled:
        parts.append(f"{len(untitled)} new posting(s) served with no title - nothing "
                     f"can be recorded without one: {keys(untitled)}")
    if unknown:
        parts.append(f"{len(unknown)} posting(s) the adapter reported as already seen "
                     f"have no record on this source - an adapter fault, nothing "
                     f"recorded: {keys(unknown)}")
    return "; ".join(parts) or None


def _skill_line(matcher, text: str, employer: str | None = None) -> str | None:
    if matcher is None or not matcher.configured:
        return None
    from .skills import summarise
    return summarise(matcher.compare(text, employer=employer))


def mark_digest_sent(conn, run_id: int) -> None:
    conn.execute("UPDATE run SET digest_sent=1 WHERE id=?", (run_id,))
    conn.commit()


def relabel(conn, config) -> dict:
    """Re-evaluate every stored posting against the current rules and profile.

    Needed because the labels are a cached judgement. Edit rules.yaml or profile.yaml
    and the postings already in the database still carry the old verdicts - which
    would mean the thing you just changed appears not to work, and a posting you just
    un-excluded stays hidden. That is the silent-failure shape again, so it gets a
    command rather than a note in the documentation.

    Triage decisions are never touched.

    A posting with a row in `posting_text` is judged again, whole, on the text first
    sight read. One without - collected before that table existed, and not rebuilt
    by `vedetta backfill-text` - has no body anywhere, and what cannot be recomputed
    is not deleted (rule B):

    1. its `rules` labels are read before anything is deleted; `profile` labels are
       never kept, they come from the title and location, which are there;
    2. the profile and the `field: title` rules are judged on the title. A rule that
       reads the body (no `field`, or anything but `title`) is not judged at all:
       its stored verdict stands, absence included. On the title alone an `unless`
       loses the body it was written for, so the rule would add a gate the body had
       lifted - and the live `language-gate` is in `exclude_if`, so that hides the
       posting. The price: a body rule added or changed since does not reach these
       postings, in either direction. "Stored" is not always first sight: a relabel
       from before P4 may have judged them on the title alone, and what it wrote
       stays;
    3. a label from point 1 is kept while its rule still exists and reads the body -
       worded as the rule is now, with only `value` from the old row. Unless that
       rule, as it reads now, is numeric (a truthy `extract`, whatever its id: rules
       are data): then the stored figure meets the current `compare` again, in this
       order. A value that is not a figure (`_stored_figure`) is kept uncompared. A
       figure above the current ceiling (`RuleEngine.above_ceiling`) is kept and not
       compared. Anything else goes to `RuleEngine.judge_figures`, and is dropped
       when it no longer passes. The ceiling comes before the comparison because
       `judge_figures` reads the limit first: the other way round, a figure above
       the ceiling with the limit missing would be dropped, and it is kept.
       - Removal only, never addition. The engine stores `str(max(found))` and
         compares nothing but that maximum, so a stored figure that fails the
         current operator and limit proves the engine, given the body, would not
         write the label either (with the rule's `extract`, `field` and ceiling as
         they were - see the last point). A miss writes no row, so an absent label
         left nothing to compare: nothing is ever added.
       - A missing limit drops the label. `judge_figures` returns None when the
         limit is None, for any body, so the twin with a text loses it too: the
         behaviour matches, and that agreement is what the tests hold it to.
         Nothing validates `compare` (configstore whitelists the key names only),
         so the case is reachable. A figure above the ceiling with the limit
         missing stays kept, by the order above;
    4. `no-target-track`, `blocked_by` and `workable` are decided on 2 and 3 together,
       or a cluster found only in the body would hand the posting `no-target-track`;
    5. its skills are left as they are: no matcher, so nothing deleted or added;
    6. it is counted, as `without_text`, so the reader is told how many; and the
       outcomes of point 3's comparison are counted as `dropped_by_compare`,
       `kept_uncompared` and `kept_above_ceiling`, present and zero when no posting
       lacks a text, because the command prints all three.
       - Removal is one-way. A dropped label takes its value with it. Lower the
         limit back and these postings are in the "absent" state, which cannot be
         decided without a body, so the label does not return; a posting with a
         text gets it back. The only undo is a database backup taken before the
         relabel.
       - The stored figure is not always the body's maximum, and nothing detects
         when it is not. A relabel from before P4 may have judged these postings on
         the title alone (point 2), and the `label` table records no provenance
         (db.py, `CREATE TABLE label`). So a title-derived figure at or under a new
         limit can be dropped wrongly. The same holds for a figure stored under an
         older `extract` or a lower ceiling than today's: the maximum the engine
         would find in the body now may be another number. And for a `field`
         widened from `body` to `all` (or removed, which means `all`): the title's
         figures join the maximum, so the stored one was the maximum of a smaller
         text than the comparison now presumes. The live `seniority-threshold` is
         `field: body`, so widening it is the edit that would set this off. None of
         the three is detected. This is a permanent limit, not an open measurement.
    """
    engine = RuleEngine(config.rules)
    profile = config.profile
    matcher = SkillMatcher(config.profile_doc)
    # The rules a kept label may come from. `field` defaults to `all`, and the engine
    # above has already refused any value but title, body or all: only `title` is
    # not body.
    body_rules: dict[str, dict] = {}
    for rule in engine.rules:
        if rule.get("id") and rule.get("field", "all") != "title":
            body_rules.setdefault(rule["id"], rule)
    # Point 2: the same rules in the same order, the body ones reduced to their id. A
    # rule with no `when` and no `extract` never fires (RuleEngine._evaluate), and the
    # id keeps its place: label_posting sorts `kept` into rules.yaml order, and
    # `blocked_by` is written in label order.
    title_engine = RuleEngine({**config.rules, "rules": [
        rule if rule.get("field") == "title" else {"id": rule.get("id")}
        for rule in engine.rules]})
    # Ids first and texts one at a time: this loop writes to `posting`, which an open
    # SELECT over it should not be reading at the same time.
    rows = conn.execute(
        """SELECT p.id, p.title, p.location, p.workable, e.display_name AS employer
           FROM posting p JOIN employer e ON e.id = p.employer_id
           ORDER BY p.id""").fetchall()

    # `to_excluded` and `to_workable` count the postings that changed side, against
    # `workable` as stored before the posting was relabelled: read with the ids
    # above, before its labels are deleted.
    stats = {"postings": 0, "workable": 0, "excluded": 0, "without_text": 0,
             "dropped_by_compare": 0, "kept_uncompared": 0, "kept_above_ceiling": 0,
             "to_excluded": 0, "to_workable": 0}
    for row in rows:
        runlock.tick()      # a sign of life, throttled: a long relabel keeps its lock
        stored = conn.execute("SELECT text FROM posting_text WHERE posting_id=?",
                              (row["id"],)).fetchone()
        if stored is not None:
            conn.execute("DELETE FROM label WHERE posting_id=?", (row["id"],))
            labels = label_posting(conn, engine, row["id"], stored[0],
                                   title=row["title"], profile=profile,
                                   location=row["location"], matcher=matcher,
                                   employer=row["employer"])
        else:
            old = conn.execute(                                          # 1
                "SELECT rule_id, value FROM label "
                "WHERE posting_id=? AND produced_by='rules'", (row["id"],)).fetchall()
            kept = []                                                    # 3
            for r in old:
                if r["rule_id"] not in body_rules:
                    continue
                rule = body_rules[r["rule_id"]]  # the rule as it reads now
                if not rule.get("extract"):
                    kept.append(_kept_label(rule, r["value"]))
                    continue
                figure = _stored_figure(r["value"])
                if figure is None:
                    kept.append(_kept_label(rule, r["value"]))
                    stats["kept_uncompared"] += 1
                elif engine.above_ceiling(rule, figure):
                    kept.append(_kept_label(rule, r["value"]))
                    stats["kept_above_ceiling"] += 1
                else:
                    # `engine`, the one `rule` came from. `title_engine` would answer
                    # the same today - the rule is passed in, and both read the limit
                    # from the same rules.yaml `profile:` block - but its own rules
                    # are bare ids, so it is the wrong engine to reason from.
                    # A label that passes comes back with the engine's
                    # `value=str(max(found))`, so a stored "05" would be re-stored
                    # as "5". Step 0 found every stored value on production already
                    # in that form, with no exception.
                    label = engine.judge_figures(rule, [figure])
                    if label is None:
                        stats["dropped_by_compare"] += 1
                    else:
                        kept.append(label)
            conn.execute("DELETE FROM label WHERE posting_id=?", (row["id"],))
            labels = label_posting(conn, title_engine, row["id"], row["title"],  # 2, 4
                                   title=row["title"], profile=profile,
                                   location=row["location"], matcher=None,  # 5
                                   employer=row["employer"], kept=kept)
            stats["without_text"] += 1                                    # 6
        stats["postings"] += 1
        blocked = bool(profile.configured and profile.blocked_by(labels))
        if blocked:
            stats["excluded"] += 1
        else:
            stats["workable"] += 1
        # Without a configured profile label_posting writes no verdict, so the stored
        # `workable` stands and nothing changes side.
        was_workable = bool(row["workable"])
        if profile.configured and was_workable and blocked:
            stats["to_excluded"] += 1
        elif profile.configured and not was_workable and not blocked:
            stats["to_workable"] += 1
    conn.commit()
    stats["places"] = placetree_mod.rebuild(conn)
    return stats


def _stored_figure(value: str | None) -> int | None:
    """The figure a numeric label stored, or None if `value` is not one.

    The engine writes `str(int)` of a non-negative figure, so only ASCII digits are
    read. Not `isdigit()`: it is True on a superscript two, on which `int()` raises,
    and relabel would stop mid-command. Not a bare `try` around `int()` either:
    that reads " 5" as 5 and "-3" as -3.
    """
    if value and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _kept_label(rule: dict, value: str | None) -> Label:
    """A label carried over from a body that is gone, worded as its rule is now.

    The defaults are RuleEngine's (`RuleEngine._evaluate` for a `when` rule,
    `RuleEngine.judge_figures` for an `extract` one): a kept label must read exactly
    as the engine would have written it. Cited by function, not by line: the line
    citations that stood here drifted twice.

    It words every kept label except a numeric one that is compared, which comes
    from `judge_figures` instead; a numeric label kept uncompared or above the
    ceiling is still worded here. Measured read-only on the replica on 2026-11-29
    (configuration identical to production, same label rows): of the 5,128
    `produced_by='rules'` labels on postings with no text, 1,451 are kept - the rule
    still exists and reads the body. Of those, 1,136 are numeric
    (`seniority-threshold`) and go through the comparison in `relabel`, so this
    function words the remaining 315: `language-gate` 188, `enrolment-required` 49,
    `clearance-required` 42, `talent-pipeline` 29, `coding-test-gate` 6,
    `visa-not-sponsored` 1. The other 3,677 are not kept at all: their rules are
    `field: title` in the live rules.yaml, and relabel recomputes them on the title.
    """
    numeric = bool(rule.get("extract"))
    return Label(rule_id=rule["id"],
                 kind=rule.get("kind", "gate" if numeric else "note"),
                 severity=rule.get("severity", "warning" if numeric else "info"),
                 explain=rule.get("explain", rule["id"]),
                 value=value, weight=rule.get("weight"))


def execute_in(conn, config, run_id: int, reporter=None,
               force_seed: bool = False, finish: bool = True,
               recorder=None) -> dict:
    """Carry out a run whose row already exists (`_execute_in`), and stop it cleanly
    if the run lock is lost.

    The lock is refreshed from every request an adapter sends (`poll`). One that
    finds it taken over - by a run that judged this one dead after
    `runlock.STALE_AFTER` without a refresh - raises `runlock.LockLost`, which no
    `except Exception` on the way can turn into a failed poll: the run stops at the
    request it was about to send. What it had finished stays recorded, source by
    source, as after any interrupted run; it is marked failed here, with the reason,
    and no digest is composed for it - its new postings are on record and in the
    interface, but no email names them. The run holding the lock now carries on.
    """
    try:
        return _execute_in(conn, config, run_id, reporter=reporter,
                           force_seed=force_seed, finish=finish, recorder=recorder)
    except runlock.LockLost as exc:
        finish_run(conn, run_id, "failed", f"stopped: {exc}")
        exc.run_id = run_id     # for the command line, which names the recovery
        raise
