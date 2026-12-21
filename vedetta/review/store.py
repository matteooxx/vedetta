"""The review's own storage: three tables, an enforced write boundary, and the
query that decides which postings get reviewed.

Nothing here talks to a model. `providers` is deliberately not imported: storage must
be testable without a network module, and this file is the one every other part of
the review writes through - the worker, the review page's buttons and the command
line.

**The boundary is enforced, not promised.** `connect()` installs a SQLite authorizer
that refuses INSERT, UPDATE and DELETE on every table but the three below, refuses
ATTACH, every DDL statement, and **every PRAGMA that assigns**. Reads are allowed,
because the candidate query reads `posting` and `posting_text`; the two runs it
needs, the baseline and the latest, arrive as arguments and are not read from `run`.
So a wrong UPDATE in this module, or in anything holding the connection it returns,
raises instead of reaching `posting` or `triage` - the operator's triage decisions
cannot be rewritten by a bug in a feature that is supposed to be optional.

A **reading** PRAGMA is allowed and an **assigning** one is not, and the distinction
was measured rather than reasoned: `PRAGMA user_version = 77` and `PRAGMA
journal_mode = DELETE` through this connection both succeeded and persisted for every
other connection, and an earlier version of this docstring said they could not.
SQLite reports the two apart by whether the authorizer's second argument is None, so
that is what decides. It also refuses the function-style forms - `PRAGMA
table_info(x)` passes `x` in the same argument - and nothing in the review needs one:
`db.connect` has already migrated and run the schema by the time the authorizer is
installed, and the only assignment this module makes, the busy timeout, is made
before it.

**What may never happen to a finished attempt, and what refuses each one.** The claim
needs three statements, not one, because each is refused by a different thing - and
two of them were open until they were measured:

* an **UPDATE** of a finished row: the `ai_review_never_rewritten` BEFORE UPDATE
  trigger in `db.SCHEMA`, not the WHERE clause of `finish()`, so a hand-written
  UPDATE through any connection is refused too;
* an **INSERT OR REPLACE** naming a row that exists: the `ai_review_never_replaced`
  BEFORE INSERT trigger. REPLACE is delete-then-insert in SQLite, so it fires no
  UPDATE trigger at all, and the forged row was accepted before that trigger existed;
* a **DELETE** of any `ai_review` row, and an **UPDATE of its `id`** under any of
  its names - `id` and the rowid aliases `rowid`, `_rowid_` and `oid`: the
  authorizer below. Nothing in the review deletes an attempt, so the denial is
  outright rather than limited to open rows by code; and the id is refused because
  `UPDATE OR REPLACE ai_review SET id = <a finished id>` on an open row made SQLite
  delete the finished one to resolve the conflict, with no trigger firing. The
  authorizer sees an UPDATE column by column, which is what makes that one cheap -
  and it reports an alias as the column "ROWID", not "id", so refusing `id` alone
  left `SET rowid = <a finished id>` deleting the finished row just the same.

The one deletion that still happens is the `ON DELETE CASCADE` from `posting`,
through the run's own connection, and it is left alone on purpose: a review of a
posting that no longer exists is evidence of nothing, and a BEFORE DELETE trigger
here would stop the run deleting a posting, which is not the review's business.

**The DELETE question was reopened, deliberately, and answered no** (ADR-0018, A3).
Clearing the queue - the CLI's `--unqueue` and the page's "Clear queue" - is the one
caller with a genuine reason to remove an `ai_review` row, a `requested` one nobody
has started. The denial stays, and clearing the queue writes the terminal outcome
`CANCELLED` instead. Four reasons, so that the next change which wants a DELETE need
not measure them again:

* a `BEFORE DELETE` trigger here could not tell a deliberate unqueue from the
  `ON DELETE CASCADE` of a posting without depending on whether the parent row is
  already gone when the child trigger fires. The paragraph above avoids that subtlety
  on purpose, and the cascade has a passing test;
* allowing the DELETE and limiting it "by code" to open rows puts the only guard in
  the caller - the shape the authorizer replaced with an enforced boundary. Undoing
  that for one button is not worth it;
* **keeping the row is better than losing it.** With `cancelled`, the record shows
  that the reader queued twenty-five and then cleared them. With a delete, the queue
  silently never existed. "A finished attempt is never rewritten" and "nothing is
  deleted" are the same rule;
* it costs one word in the vocabulary (`CANCELLED` below) and no new mechanism.

**The two hashes, and which decides what.** They are both hashes of the advert and
they decide different things, and substituting one for the other is the defect this
docstring exists to prevent:

* `uncut_hash` - of title, location and the **whole stored text** - is what
  eligibility, staleness and coverage use. It does not move when
  `limits.max_advert_chars` moves, which is the whole point: an edit to that limit
  must review nothing automatically.
* `input_hash` - of the block **as sent**, cut to that limit - is what quote
  verification uses, because a quotation can only be checked against the bytes the
  model actually saw. It is the key of `ai_input`.

Compare `input_hash` where `uncut_hash` is meant and every advert longer than either
limit becomes an automatic candidate for ever, re-reviewed on every cycle out of a
configuration edit nobody connected to it.

Both hashes come from `review.prompt`, through its public `block_hash()`, and the
block itself from its `uncut_block()`. This module assembles nothing and hashes
nothing of its own: two implementations of one hash can silently disagree, and
nothing would say so.

**Coverage does not import `facets`.** `coverage()` applies the same two conditions
(`workable = 1`, `closed_run IS NULL`) itself, so that a change to the facet query
cannot silently change what the review counts. What ties the two together is a test,
and it compares **which postings** and not how many: the ids `_population` walks
against the ids `facets.page(conn, Selection())` returns. Counts were not enough and
that was measured - adding one clause to `facets._clauses` left the count-only
version green, because no fixture had a posting the new clause excluded. The import
direction also stays one-way: nothing outside the review package imports the review
package (G1), and the review package does not reach back into the facets.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from vedetta import db
from vedetta.review import prompt

# The only three tables anything in the review may write.
TABLES = ("ai_review", "ai_state", "ai_input")

# Attempts per posting, per request. Three, then the posting is listed as failed with
# a button; see `_spent` for what "per request" can and cannot mean here.
MAX_ATTEMPTS = 3

# An attempt that has not reached a terminal outcome yet.
OPEN_OUTCOMES = ("requested", "running")

# Failures of the posting: something about this advert or this reply. They consume an
# attempt.
POSTING_FAILURES = ("unreadable", "cut_off", "input_cut", "timeout", "interrupted")

# Failures of the endpoint: nothing to do with the advert. They consume none - the
# whole retry policy rests on this split, so it is written once, here.
ENDPOINT_FAILURES = ("unreachable", "refused", "busy", "misconfigured")

# The reader cancelled a queued attempt **before it started**: the CLI's `--unqueue`
# and the page's "Clear queue". Terminal, and deliberately in **neither** failure
# tuple, because nothing was sent: it is no failure of the posting, so it consumes
# none of its three attempts (`attempts` below), and none of the endpoint, so it says
# nothing about whether the server can be reached. A posting whose only row is this is
# `waiting` in `coverage` and a candidate again - which is the behaviour that lets a
# reader queue twenty-five, think again, clear them, and queue them later.
#
# It exists because clearing the queue does **not** delete the row (ADR-0018, A3);
# see the DELETE paragraph in the module docstring for why keeping it is the better
# record.
CANCELLED = "cancelled"

TERMINAL_OUTCOMES = ("ok", CANCELLED) + POSTING_FAILURES + ENDPOINT_FAILURES
OUTCOMES = OPEN_OUTCOMES + TERMINAL_OUTCOMES

# What may ask for a review. `new` is the worker's own pick, and the only trigger the
# daily cap charges (ADR-0018, A7). `backlog` is a person asking in bulk: "Queue 25
# older", `vedetta ai-review --queue`, and the rows `vedetta ai-review --drain` opens
# itself. `reader` is a person asking again for one retired posting - the "Try
# again" button or `vedetta ai-review --retry` (ADR-0018, A8) - and is not charged
# to the daily cap either.
TRIGGERS = ("new", "backlog", "reader")

# 30 s. `db.connect` sets no busy timeout at all, so a concurrent
# run would wait only the standard library's default (5 s) and then fail - and the
# review must be unable to make a run fail through the database.
BUSY_TIMEOUT_MS = 30_000

# The key the lease lives under in `ai_state`.
LEASE_KEY = "lease"

# The columns `start` and `finish` may write. A name outside this tuple is refused by
# name rather than interpolated into SQL: `id`, `posting_id`, `trigger`,
# `requested_at`, `outcome` and the two timestamps are the functions' own business.
FIELDS = (
    "error", "dialect", "endpoint_host", "hosted", "model", "model_reported",
    "prompt_version", "request_hash", "input_hash", "uncut_hash", "input_basis",
    "text_origin", "text_chars", "sent_chars", "asked", "asked_hash", "marks",
    "reply", "prompt_tokens", "output_tokens", "duration_ms",
)

_WRITE_ACTIONS = frozenset({sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE,
                            sqlite3.SQLITE_DELETE})

# The two tables a DELETE is allowed on: `ai_state`, because releasing the lease is a
# delete, and `ai_input`, which nothing in the review deletes from. What protects a
# block some attempt points at is the foreign key from `ai_review.input_hash`, not
# this list: a referenced block cannot be deleted, one no attempt references can be
# (docs/data-model.md). **Not `ai_review`** - see the module docstring. Clearing a
# queue of `requested` rows was the one reason to add it here, and the answer was no:
# it writes `CANCELLED` instead. The four reasons are in the docstring; this list is
# not the place to relitigate them.
DELETABLE = ("ai_state", "ai_input")

# Every DDL action, plus ATTACH and DETACH. **Which of these entries is doing work
# was measured, and most are not.** For `CREATE TEMP TABLE` the only callback SQLite
# makes is an INSERT on `sqlite_temp_master`, and for `DROP TABLE` a DELETE on
# `sqlite_master`: both are refused by the per-table rule above before the DDL
# action code is ever offered, so a mutation removing those entries leaves every
# test green. The ones that are reached and refused here are `ATTACH` and `REINDEX`.
# The rest stay as the statement of intent and in case a future SQLite reports the
# DDL callback first; they are not what a test is proving.
_DENIED_ACTIONS = frozenset({
    sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
    sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_CREATE_VTABLE,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_DROP_VTABLE,
    sqlite3.SQLITE_DROP_TEMP_TABLE, sqlite3.SQLITE_DROP_TEMP_INDEX,
    sqlite3.SQLITE_DROP_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX,
})


# ---- the connection and its boundary ---------------------------------------------

def _authorizer(action, arg1, arg2, dbname, source):
    """Deny a write outside the three tables, a DELETE on `ai_review` or an UPDATE of
    its `id` - or of the same id through `rowid`, `_rowid_` or `oid` - an ATTACH, any
    DDL, and any PRAGMA that assigns. Allow every read.

    Returning SQLITE_DENY makes the statement raise at prepare time, so a denial is
    loud: there is no version of this that quietly writes nothing.
    """
    if action in _WRITE_ACTIONS:
        # arg1 is the table for INSERT, UPDATE and DELETE alike. Per-table, not a
        # blanket refusal: the review has to be able to write its own three.
        if arg1 not in TABLES:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_DELETE and arg1 not in DELETABLE:
            return sqlite3.SQLITE_DENY
        # arg2 is the column for an UPDATE, one callback each. Moving an attempt's
        # id is how `UPDATE OR REPLACE` made SQLite delete a finished row to resolve
        # the conflict, with no trigger firing. Measured: `id` in any case arrives as
        # "id", the declared name, while `rowid`, `_rowid_` and `oid` in any case all
        # arrive as "ROWID" - and that spelling of the same move was accepted.
        if (action == sqlite3.SQLITE_UPDATE and arg1 == "ai_review"
                and arg2 in ("id", "ROWID")):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    if action in _DENIED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        # arg2 is None for a read and carries the value of an assignment - or the
        # argument of a function-style pragma, which is refused with it. Nothing in
        # the review assigns a pragma after `connect` has.
        return sqlite3.SQLITE_OK if arg2 is None else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def connect(path) -> sqlite3.Connection:
    """`db.connect`, then the busy timeout, then the authorizer - in that order.

    The order is not cosmetic. `db.connect` runs the schema script, which is DDL the
    authorizer must deny, and the timeout is set with a PRAGMA.
    """
    conn = db.connect(path)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.set_authorizer(_authorizer)
    return conn


# ---- small state, and the lease --------------------------------------------------

def _write(conn, sql, params=()) -> sqlite3.Cursor:
    """One write, committed - and **no transaction left open if it fails**.

    A statement a trigger aborts or the authorizer refuses leaves the implicit
    transaction open, and with it SQLite's write lock. Measured while writing these
    tests: after a refused write on the review's connection, the run's own
    connection failed with "database is locked". The review must be unable to make a
    run fail by holding the database (the end ADR-0018's G9 serves for the model
    call), so every writer in this module goes through here, and a failure gives the
    lock back before raising.
    """
    try:
        cursor = conn.execute(sql, params)
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    conn.commit()
    return cursor


def state_get(conn, key) -> str | None:
    row = conn.execute("SELECT value FROM ai_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def state_set(conn, key, value, *, now) -> None:
    _write(conn,
           "INSERT INTO ai_state (key, value, at) VALUES (?,?,?) "
           "ON CONFLICT(key) DO UPDATE SET value = excluded.value, at = excluded.at",
           (key, str(value), now))


def _moment(stamp: str) -> datetime:
    """A stored timestamp as an instant. Naive is read as UTC, like `runlock`."""
    when = datetime.fromisoformat(stamp)
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _held(raw) -> tuple[dict, datetime | None]:
    """A stored lease as (holder mapping, expiry) - and ({}, None) when it is not
    readable as one, which is treated as free.

    Every shape the value can have arrives here, not only the one this module
    writes: a bare number, a list, text that is not JSON, an object with no `until`,
    an `until` that is not a timestamp. `lease_take` and `lease_release` both read
    it through this function, so they cannot disagree about what a corrupt lease
    means - they did, and a release on a value of `"5"` raised AttributeError while
    a take on the same value quietly succeeded.
    """
    try:
        held = json.loads(raw)
    except ValueError:
        return {}, None
    if not isinstance(held, dict):
        return {}, None
    try:
        return held, _moment(held["until"])
    except (ValueError, KeyError, TypeError):
        return held, None


def lease_take(conn, holder, seconds, *, now) -> bool:
    """Take or renew the one-call-at-a-time lease. False if somebody else holds it.

    An expired lease is takeable: the process holding it may have been killed, and a
    lease nobody can take is a feature that stops working in silence.

    **The read and the write are one transaction**, opened with BEGIN IMMEDIATE so
    that SQLite's own write lock serialises two takers. Read first and write after -
    as this did until it was measured - and two holders both come away believing
    they have it: the worker thread and the page's button run in one process with a
    connection each, release the interleaving in the gap between the read and the
    write, and the second take overwrites the first with no error anywhere. BEGIN
    IMMEDIATE takes the lock before the read, so the second taker waits (up to
    `BUSY_TIMEOUT_MS`), then reads what the first committed and loses.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        raw = state_get(conn, LEASE_KEY)
        if raw:
            held, until = _held(raw)
            if (until is not None and until > _moment(now)
                    and held.get("holder") != holder):
                conn.rollback()
                return False
        # state_set commits, which closes the transaction opened above.
        state_set(conn, LEASE_KEY, json.dumps({
            "holder": holder,
            "until": (_moment(now) + timedelta(seconds=seconds)).isoformat(
                timespec="seconds"),
        }), now=now)
        return True
    finally:
        if conn.in_transaction:
            conn.rollback()


def lease_release(conn, holder) -> None:
    """Release the lease, but only if `holder` is the one holding it.

    A release by anybody else is a no-op: releasing another process's lease would
    let two model calls run at once, which is the thing the lease is for. A lease
    that cannot be read as one belongs to nobody, so it is not released either - it
    is left for the next `lease_take`, which treats it as free.
    """
    raw = state_get(conn, LEASE_KEY)
    if not raw:
        return
    held, _until = _held(raw)
    if held.get("holder") != holder:
        return
    _write(conn, "DELETE FROM ai_state WHERE key = ?", (LEASE_KEY,))


# ---- the block as sent -----------------------------------------------------------

def store_input(conn, text, *, now) -> str:
    """Keep the block as sent, content-addressed, and return its hash.

    One row per **distinct block**, not one per attempt: three attempts on the same
    advert share one row, and INSERT OR IGNORE is what makes that true without a
    read-then-write race. The returned hash is `Request.input_hash` for the same
    block - the same `prompt.block_hash`, not a second implementation - which is
    what lets `ai_review.input_hash` reference this row.
    """
    digest = prompt.block_hash(text)
    _write(conn,
           "INSERT OR IGNORE INTO ai_input (hash, text, stored_at) VALUES (?,?,?)",
           (digest, text, now))
    return digest


def input_text(conn, input_hash) -> str | None:
    """The block that was **sent**, for rechecking an old review's quotations.

    This is the whole reason `ai_input` exists. `reread-text` overwrites
    `posting_text` in place (`vedetta/reread.py:519-522`), so by the time anybody
    rechecks a quotation the posting's stored words may be different ones - and
    verifying against them would either fail a quotation the model copied correctly
    or pass one it did not. A quotation is evidence only against the bytes the model
    saw, which are these. Never substitute the posting's current text.
    """
    row = conn.execute("SELECT text FROM ai_input WHERE hash = ?",
                       (input_hash,)).fetchone()
    return None if row is None else row[0]


# ---- the three writers of `ai_review` --------------------------------------------

def _checked(fields) -> dict:
    if fields is None:
        return {}
    if not isinstance(fields, dict):
        raise ValueError(f"fields must be a mapping of column to value; it is a "
                         f"{type(fields).__name__}.")
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        raise ValueError(
            f"ai_review has no writable column {unknown}. The writable ones are "
            f"{', '.join(FIELDS)}; the outcome and the timestamps are set by "
            f"request(), start() and finish() themselves.")
    return dict(fields)


def request(conn, posting_id, trigger, *, now) -> int:
    """Open an attempt: one `requested` row, before anything is sent."""
    if trigger not in TRIGGERS:
        raise ValueError(f"trigger must be one of {', '.join(TRIGGERS)}; it is "
                         f"{trigger!r}.")
    cursor = _write(
        conn, "INSERT INTO ai_review (posting_id, trigger, outcome, requested_at) "
              "VALUES (?,?,'requested',?)", (posting_id, trigger, now))
    return int(cursor.lastrowid)


def start(conn, review_id, fields, *, now) -> None:
    """`requested` -> `running`, with what is known before the call is made."""
    extra = _checked(fields)
    sets = "".join(f", {name} = ?" for name in extra)
    cursor = _write(
        conn, f"UPDATE ai_review SET outcome = 'running', started_at = ?{sets} "
              f"WHERE id = ? AND outcome = 'requested'",
        (now, *extra.values(), review_id))
    if not cursor.rowcount:
        raise ValueError(
            f"ai_review row {review_id} is not a requested attempt, so it cannot be "
            f"started: it is finished, already running, or not there at all.")


def finish(conn, review_id, outcome, fields, *, now) -> None:
    """Write the terminal outcome of an attempt. Never a second time.

    The WHERE clause deliberately does **not** exclude a finished row: the trigger
    `ai_review_never_rewritten` is what refuses that, so the refusal holds for a
    hand-written UPDATE through any connection as well as for this function.
    """
    if outcome not in TERMINAL_OUTCOMES:
        raise ValueError(
            f"finish() writes a terminal outcome, one of "
            f"{', '.join(TERMINAL_OUTCOMES)}; it was given {outcome!r}.")
    extra = _checked(fields)
    sets = "".join(f", {name} = ?" for name in extra)
    cursor = _write(
        conn, f"UPDATE ai_review SET outcome = ?, finished_at = ?{sets} "
              f"WHERE id = ?", (outcome, now, *extra.values(), review_id))
    if not cursor.rowcount:
        raise ValueError(f"there is no ai_review row {review_id} to finish.")


def cancel(conn, review_id, *, now, error) -> bool:
    """`requested` -> `cancelled`, **and only from `requested`**. True if it moved.

    The queue's clear button, and the **only** writer of `CANCELLED`.

    **The guard is in the statement, not in the caller, and that is this function's
    whole reason for existing.** `unqueue` reads the waiting rows once and then writes
    them one at a time, each committed on its own, so the window between the read and
    any one write is as long as the rows before it take. A worker that calls `start()`
    inside that window has a **running** row - a call in flight, money or minutes
    already spent - and `finish()` would stamp it `cancelled` with the words "nothing
    was sent", which is false: the trigger `ai_review_never_rewritten` permits an
    UPDATE from `running`, and `finish`'s WHERE clause names only the id. The model's
    answer would then be lost twice over, because that worker's own `finish(ok)` fails
    against a row that is already terminal.

    So the condition goes where SQLite can test it under the write lock. Nothing is
    read first and acted on afterwards, there is nothing for a caller to forget, and a
    race is reported as `False` - "it had started, so it was left alone" - rather than
    as a cancelled attempt that was really being made. This is the race `lease_take`
    closes - a read, then a write that trusts it - in another place, and it gets the
    same answer: the decision is made under SQLite's write lock.

    **Not a widening of `finish`.** `finish`'s missing outcome guard is deliberate:
    the trigger is what refuses a rewrite there, so the refusal holds for any
    hand-written UPDATE too. This guard is a different and narrower claim - *only a row
    that has not started may be cancelled* - and it belongs to the one caller that
    makes it.
    """
    cursor = _write(
        conn, "UPDATE ai_review SET outcome = ?, finished_at = ?, error = ? "
              "WHERE id = ? AND outcome = 'requested'",
        (CANCELLED, now, error, review_id))
    return bool(cursor.rowcount)


def attempts(conn, posting_id, request_hash) -> int:
    """How many attempts this posting has spent on this request.

    Only a **failure of the posting** counts. A failure of the endpoint consumes
    none: a model that was unreachable has said nothing about the advert, and
    counting it would retire a posting for an outage.
    """
    marks = ",".join("?" * len(POSTING_FAILURES))
    row = conn.execute(
        f"SELECT count(*) FROM ai_review WHERE posting_id = ? "
        f"AND request_hash IS ? AND outcome IN ({marks})",
        (posting_id, request_hash, *POSTING_FAILURES)).fetchone()
    return int(row[0])


# ---- the population, the candidates, the coverage --------------------------------

_OPEN_MARKS = ",".join("?" * len(OPEN_OUTCOMES))
_FAILURE_MARKS = ",".join("?" * len(POSTING_FAILURES))

# Open and workable, which is `facets.Selection()`'s population, written out here
# rather than imported (see the module docstring).
_POPULATION = f"""
SELECT p.id AS id, p.title AS title, p.location AS location,
       p.first_seen_run AS first_seen_run,
       t.text AS text, t.origin AS origin,
       (SELECT r.uncut_hash FROM ai_review r
          WHERE r.posting_id = p.id AND r.outcome = 'ok'
          ORDER BY r.id DESC LIMIT 1) AS latest_ok,
       (SELECT count(*) FROM ai_review r
          WHERE r.posting_id = p.id AND r.outcome = 'ok') AS ok_rows,
       (SELECT count(*) FROM ai_review r
          WHERE r.posting_id = p.id AND r.outcome IN ({_OPEN_MARKS})) AS open_rows,
       (SELECT count(*) FROM ai_review r
          WHERE r.posting_id = p.id AND r.outcome IN ({_FAILURE_MARKS})
            AND r.id > coalesce((SELECT max(ok.id) FROM ai_review ok
                                   WHERE ok.posting_id = p.id
                                     AND ok.outcome = 'ok'), 0)) AS failures_since_ok
FROM posting p
LEFT JOIN posting_text t ON t.posting_id = p.id
WHERE p.workable = 1 AND p.closed_run IS NULL
ORDER BY p.id
"""


def _uncut_hash(title, location, text, origin) -> str:
    """A posting's **current** staleness hash, from its stored words.

    `prompt`'s own two functions, with no request built and no limit invented: the
    block as the prompt assembles it, hashed as the prompt hashes it. If either ever
    changes, this moves with it, which is the point.
    """
    return prompt.block_hash(prompt.uncut_block(title, location, text, origin))


def _spent(failures_since_ok) -> bool:
    """Whether this posting has given up: three posting failures **since its latest
    `ok` row**, counted whatever the `request_hash`, and all of them when it has no
    `ok` row at all (ADR-0018, A2).

    **This is not the rule first written down for the review, and the change is
    deliberate.** That rule counted attempts per `request_hash`, which `attempts()`
    above still does; read literally, it handed a fresh three to any posting whose
    criteria had been edited. So the first version of this function used the worst
    count over every `request_hash` ever recorded, so that a configuration edit could
    not re-arm a posting that had given up. That kept the edit from re-arming anything
    and retired postings that had never given up on anything, in two ways both of
    which were measured:

    * a posting whose text changes three times, failing **once** and succeeding
      **once** on each text, has three failures spread over three requests and has
      never failed twice on anything - and was retired for ever;
    * a posting that times out three times, is then asked for by hand and
      **succeeds**, and whose text then changes - the cure worked, and it was still
      retired.

    Both sat silently in `stale` for ever: no error, no symptom, no way back. Taking
    the latest `ok` row as the line fixes both, because a success says the posting is
    readable and what came before it is spent history. It still keeps what the
    worst-count version was for - a configuration edit must not re-arm a spent
    posting: the three failures of a posting that never succeeded are all after its
    (non-existent) latest `ok`, so they all still count, whatever hash the next
    request would have.

    **And it cuts the other way too, which is the part worth saying plainly: this
    rule is stricter than the per-hash one, not more permissive.** Measured by an
    independent oracle over 120 generated scenarios, 11 diverge from the per-hash
    rule and every one of them the same way - the code retires a posting that rule
    kept. Three posting failures split across two `request_hash` groups, two under
    one and one under the next, were not spent when the count was per group and are
    spent now. So "three attempts per `request_hash`" is **not** what the automatic
    path enforces: the automatic budget is three posting failures **since the last
    success**, which bounds what one posting can ever cost in model calls, and an
    edit to the criteria between two failures does not buy a fresh three.

    The way back for a retired posting is a person's (ADR-0018, A8): "Try again" on
    the review page, or `vedetta ai-review --retry POSTING_ID --apply`, opens one
    `reader` row for that one posting, which buys at most one attempt and is not
    charged to the daily cap; who may ask is `retry_refusal`'s rule. A failure leaves
    the posting retired; a success is a new latest `ok` row, and so clears the count.
    """
    return (failures_since_ok or 0) >= MAX_ATTEMPTS


def _population(conn) -> list[dict]:
    """One record per open workable posting, with everything the clauses need."""
    rows = conn.execute(_POPULATION,
                        (*OPEN_OUTCOMES, *POSTING_FAILURES)).fetchall()
    ok_hashes: dict[int, set] = {}
    for row in conn.execute(
            "SELECT posting_id, uncut_hash FROM ai_review WHERE outcome = 'ok'"):
        ok_hashes.setdefault(row[0], set()).add(row[1])
    out = []
    for row in rows:
        out.append({
            "id": row["id"],
            "first_seen_run": row["first_seen_run"],
            "hash": _uncut_hash(row["title"], row["location"], row["text"],
                                row["origin"]),
            "ok_hashes": ok_hashes.get(row["id"], set()),
            "ok_rows": row["ok_rows"],
            "latest_ok": row["latest_ok"],
            "in_flight": bool(row["open_rows"]),
            "spent": _spent(row["failures_since_ok"]),
        })
    return out


def candidates(conn, *, baseline, latest_run, limit) -> list[int]:
    """The postings an automatic review may take next, newest work first.

    A posting is a candidate when it is open and workable, and **either**

    (a) its `first_seen_run` is after `baseline` and at or below `latest_run` - the
        latest finished or failed run - and it has no `ok` review of its current
        input; **or**
    (b) its **latest** `ok` review's `uncut_hash` differs from its current one and
        it has no `ok` review of its current input, whatever its `first_seen_run`.

    **And in both: its attempts are not spent, and it has no `requested` or
    `running` row.**

    `baseline` and `latest_run` are arguments rather than queries so that a test can
    put a posting on either side of either bound without writing run rows. A `None`
    for either means the bounds are not known yet, and then clause (a) selects
    nothing: enabling the review must not start hours of work on the whole history.

    Clause (a)'s postings come before clause (b)'s, because `limit` is a real bound
    and a new posting must be reviewed at once: a backlog of changed texts would
    otherwise push every new posting into later days, which is the hard constraint
    the whole bounding exists to protect.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError(f"limit must be a whole number of postings; it is "
                         f"{limit!r}.")
    fresh: list[int] = []
    changed: list[int] = []
    for rec in _population(conn):
        # Not twice over: without this the worker opens a second request for a
        # posting the reader has just queued by hand.
        if rec["in_flight"]:
            continue
        # Without this, a posting that has used up its three attempts has no `ok`
        # row at all, so clause (a) would select it for ever.
        if rec["spent"]:
            continue
        # "No `ok` review of the current input", the half of each clause that stops
        # a review repeating for ever. A finished row is never rewritten, so every
        # `ok` row a posting has ever had is still there.
        #
        # **Where it bites in each clause, measured and not assumed.** In clause (a)
        # it is the whole of the clause's end: a new posting stays inside the run
        # bounds for ever, so without this term every reviewed posting would be sent
        # again on every cycle. In clause (b) it is NOT what stops a re-reviewed
        # posting coming back - naming the **latest** `ok` row does that, because
        # after a re-review the latest row's hash is the current one and the
        # differs-term is false on its own. What it does close in (b) is the text
        # changed back: the latest `ok` row is the review of H1 while the stored text
        # is H0 again, so
        # "the latest differs from the current" is true, yet there is already an `ok`
        # review of exactly these words and sending them again would spend a call to
        # learn nothing. Both are tested; the mutation that removes this term is red
        # on the second, which is the only one that moves.
        reviewed = rec["hash"] in rec["ok_hashes"]
        if (baseline is not None and latest_run is not None
                and baseline < rec["first_seen_run"] <= latest_run
                and not reviewed):
            fresh.append(rec["id"])
        elif (rec["latest_ok"] is not None and rec["latest_ok"] != rec["hash"]
                and not reviewed):
            changed.append(rec["id"])
    return (fresh + changed)[:limit]


def current(conn, posting_id) -> dict | None:
    """The posting's current review: the latest `ok` row whose `uncut_hash` is the
    posting's own, or None.

    Not "the latest `ok` row". Re-read a text to H1 and back to H0 and the latest
    `ok` row is the review of H1 while the stored text is H0 again, so that row is a
    review of words that are no longer there - and the page would show it without
    saying so. The page's "stale, text changed since" row is a different question,
    asked of the review list, not of this function.
    """
    row = conn.execute(
        "SELECT p.title AS title, p.location AS location, t.text AS text, "
        "       t.origin AS origin "
        "FROM posting p LEFT JOIN posting_text t ON t.posting_id = p.id "
        "WHERE p.id = ?", (posting_id,)).fetchone()
    if row is None:
        return None
    digest = _uncut_hash(row["title"], row["location"], row["text"], row["origin"])
    found = conn.execute(
        "SELECT * FROM ai_review WHERE posting_id = ? AND outcome = 'ok' "
        "AND uncut_hash = ? ORDER BY id DESC LIMIT 1",
        (posting_id, digest)).fetchone()
    return None if found is None else dict(found)


def latest_ok(conn, posting_id) -> dict | None:
    """The latest `ok` row, **whatever** its `uncut_hash`, or None.

    **This is not `current()`, and the difference is the point.** `current()` is the
    review of the words that are stored now. This is the latest review there is,
    which may be of words that have since been overwritten - and it is the row the
    page shows **tagged "stale, text changed since"** when `current()` returns None.
    Showing it **without** that tag is precisely the defect
    `current()` exists to prevent: re-read a text to H1 and back to H0 and this
    returns the review of H1 while the stored text is H0 again, so a page that
    printed it plainly would be reporting a judgement of words nobody can read any
    more, and saying nothing about it.

    So: `current()` to show a review; this one only to show a review **with** the
    reason it may no longer hold.
    """
    row = conn.execute(
        "SELECT * FROM ai_review WHERE posting_id = ? AND outcome = 'ok' "
        "ORDER BY id DESC LIMIT 1", (posting_id,)).fetchone()
    return None if row is None else dict(row)


def coverage(conn) -> dict:
    """How much of the open workable population has been reviewed.

    The four buckets **partition** `facets.total(conn, facets.Selection())`: every
    open workable posting is in exactly one, in this precedence - `reviewed` (an
    `ok` row of its current input), `stale` (not reviewed but reviewed once),
    `failed` (neither, and its attempts are spent), `waiting` (everything else).

    `in_flight` is returned **beside** the four and is explicitly **not** part of
    the partition: a posting can be reviewed and in flight at once, because the
    reader can always ask again for a posting that already has a review.
    """
    out = {"reviewed": 0, "stale": 0, "failed": 0, "waiting": 0, "in_flight": 0}
    for rec in _population(conn):
        if rec["in_flight"]:
            out["in_flight"] += 1
        if rec["hash"] in rec["ok_hashes"]:
            out["reviewed"] += 1
        elif rec["ok_rows"]:
            out["stale"] += 1
        elif rec["spent"]:
            out["failed"] += 1
        else:
            out["waiting"] += 1
    return out


def retry_refusal(conn, posting_id) -> str | None:
    """Why a person may not try this posting again (ADR-0018, A8), or None if they may.

    The rule about the posting, written once for the two ways a person asks - `vedetta
    ai-review --retry` and the review page's "Try again" - so that the two cannot
    disagree about which posting may be asked for. It **only reads**: `retry` asks it
    inside the transaction that opens the one `reader` row, and a preview asks it and
    writes nothing.

    What it does not ask is whether the review is switched on and its file usable.
    Each caller refuses those itself, before it opens any database (the page answers a
    plain 404 while the review is off, A7), so they cannot live in a function that is
    handed a connection.

    The facts are `_population`'s - the same `spent`, `in_flight` and current hash that
    `candidates` and `coverage` use - so "retired" here is exactly what is counted as
    `failed`, or as `stale` with its attempts spent, everywhere else.
    """
    rec = next((r for r in _population(conn) if r["id"] == posting_id), None)
    if rec is None:
        known = conn.execute("SELECT 1 FROM posting WHERE id = ?",
                             (posting_id,)).fetchone()
        if known is None:
            return f"there is no posting {posting_id}."
        return (f"posting {posting_id} is no longer open and workable, so no worker "
                f"would ever take a row for it.")
    return _refusal(rec)


def _refusal(rec) -> str | None:
    """`retry_refusal` for one record of `_population`, so that a page listing every
    open workable posting can ask it of each row from one read, not one read a row.

    A posting that has no record - closed, unworkable, unknown - is `retry_refusal`'s
    to answer: only it has the connection to tell those apart.
    """
    posting_id = rec["id"]
    if rec["in_flight"]:
        return (f"posting {posting_id} already has a requested or running attempt: it "
                f"will be worked without being asked for again.")
    if rec["hash"] in rec["ok_hashes"]:
        return (f"posting {posting_id}'s current text already has an ok review: there "
                f"is nothing to try again, and a call would spend on words already "
                f"reviewed.")
    if not rec["spent"]:
        return (f"posting {posting_id} is not retired: it is still a candidate: "
                f"queueing it, or the automatic path, reaches it.")
    return None


def retry(conn, posting_id, *, now) -> tuple[int | None, str | None]:
    """Ask again for one retired posting: (the new `reader` row's id, None), or
    (None, why not) having written nothing (ADR-0018, A8).

    **The check and the write are one transaction**, for the reason `lease_take` is
    one. Checked first and written after, two presses of "Try again", or the page and
    `--retry --apply` at once, both pass the check before either writes, and the
    posting gets two `reader` rows - two attempts where a person asked for one. BEGIN
    IMMEDIATE takes SQLite's write lock before the read, so the second asker waits on
    it (up to `BUSY_TIMEOUT_MS`, then "database is locked" is raised to the caller),
    reads the row the first committed, and is refused as in flight.

    Whether the review is on and its file usable is the caller's to refuse, before it
    connects (A7): see `retry_refusal`. Precondition: no transaction is open on
    `conn`, since BEGIN inside one raises.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        why = retry_refusal(conn, posting_id)
        if why is not None:
            return None, why
        # request commits, which closes the transaction opened above.
        return request(conn, posting_id, "reader", now=now), None
    finally:
        if conn.in_transaction:
            conn.rollback()
