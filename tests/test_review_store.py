"""The review's storage: the boundary, the trigger, the candidates, the coverage.

This is the part of the review that touches the database holding the operator's
triage decisions, so most of what is here is a test of something **not** happening:
a write that does not reach `posting`, a finished attempt that is not rewritten, a
configuration edit that does not re-review the whole population, a posting that
does not stay a candidate for ever.

Three things are proved through the public path only, on purpose:

* the hash the review compares is `prompt.build(...).uncut_hash` - the value a real
  request records - and never a hash this test or `store` computes its own way, so a
  second implementation could not hide behind a green suite;
* the four coverage buckets are summed against `facets.total(conn, Selection())`
  itself, through the review's own connection, so a change to either definition of
  "open and workable" shows up here rather than in a count nobody checks;
* the trigger is tested through a hand-written UPDATE on a plain `db.connect()` as
  well as through `finish()`, because "enforced rather than promised" is the claim.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest

from vedetta import db as db_mod
from vedetta import facets
from vedetta.review import prompt, store

NOW = "2026-12-01T10:00:00+00:00"
LIMIT = 4000
BRIEF = "Platform work, remote, no on-call."
CRITERIA = [{"id": "remote", "ask": "Is the work remote?"}]
ORIGIN = "first-sight"

H0 = "The first body of this advert, as it was first stored."
H1 = "A different body entirely, after a re-read of the detail page."
H2 = "A third body, after the employer edited the advert again."
H3 = "A fourth body, which nobody has reviewed yet."
LONG = "word " * 3000      # 15,000 characters: longer than any limit used here


def expected_hash(title, location, text, origin=ORIGIN, limit=LIMIT) -> str:
    """The `uncut_hash` a real request records, by the public path and nothing else."""
    advert = prompt.advert_block(title, location, text, origin, limit)
    return prompt.build(advert, BRIEF, CRITERIA).uncut_hash


class World:
    """A database with postings, and reviews written through `store` only."""

    def __init__(self, raw, conn):
        self.raw = raw
        self.conn = conn

    # --- the run's side of the database, written through a plain connection ---
    def posting(self, pid, *, first_seen_run=5, text=H0, title=None,
                location="Dublin, Ireland", workable=1, closed_run=None,
                dup_of=None, is_pipeline=None, is_remote=0, is_hybrid=0,
                published_at=None):
        title = title or f"Engineer {pid}"
        self.raw.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, first_seen_run, last_seen_run, closed_run,
                    workable, dup_of, is_pipeline, is_remote, is_hybrid,
                    published_at)
               VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, title, title.lower(), location, location.lower(), first_seen_run,
             first_seen_run, closed_run, workable, dup_of, is_pipeline, is_remote,
             is_hybrid, published_at))
        if text is not None:
            self.raw.execute(
                "INSERT INTO posting_text (posting_id, text, origin, stored_at) "
                "VALUES (?,?,?,?)", (pid, text, ORIGIN, NOW))
        self.raw.commit()
        return pid

    def retext(self, pid, text):
        """What `reread-text` does: the stored text overwritten in place."""
        self.raw.execute("UPDATE posting_text SET text = ? WHERE posting_id = ?",
                         (text, pid))
        self.raw.commit()

    def stored(self, pid) -> tuple:
        row = self.raw.execute(
            "SELECT p.title, p.location, t.text, t.origin FROM posting p "
            "LEFT JOIN posting_text t ON t.posting_id = p.id WHERE p.id = ?",
            (pid,)).fetchone()
        return tuple(row)

    # --- the review's side, written through `store` and its authorizer ---
    def review(self, pid, outcome="ok", *, request_hash="rq1", trigger="backlog",
               limit=LIMIT, text=None):
        """One whole attempt, the way the worker will run it."""
        title, location, stored, origin = self.stored(pid)
        advert = prompt.advert_block(title, location,
                                     stored if text is None else text, origin, limit)
        req = prompt.build(advert, BRIEF, CRITERIA)
        digest = store.store_input(self.conn, req.advert.block, now=NOW)
        review_id = store.request(self.conn, pid, trigger, now=NOW)
        store.start(self.conn, review_id, {
            "dialect": "ollama", "model": "a-model", "request_hash": request_hash,
            "prompt_version": prompt.PROMPT_VERSION, "input_hash": digest,
            "uncut_hash": req.uncut_hash, "input_basis": advert.basis,
            "text_origin": origin, "text_chars": advert.chars,
            "sent_chars": advert.sent_chars, "asked_hash": req.asked_hash,
        }, now=NOW)
        fields = {"reply": "{}", "marks": "{}"} if outcome == "ok" \
            else {"error": f"{outcome} happened"}
        store.finish(self.conn, review_id, outcome, fields, now=NOW)
        return review_id

    def count(self, table) -> int:
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture()
def world(tmp_path):
    path = tmp_path / "vedetta.db"
    raw = db_mod.connect(path)
    raw.execute("INSERT INTO employer (id, key, display_name) "
                "VALUES (1,'alpha','Alpha')")
    for run_id in range(1, 11):
        raw.execute("INSERT INTO run (id, started_at, trigger, state) "
                    "VALUES (?,?,'cron','finished')", (run_id, NOW))
    raw.commit()
    conn = store.connect(path)
    try:
        yield World(raw, conn)
    finally:
        conn.close()
        raw.close()


# ---- the boundary ----------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "UPDATE posting SET workable = 0 WHERE id = 1",
    "DELETE FROM posting WHERE id = 1",
    "UPDATE posting_text SET text = 'gone' WHERE posting_id = 1",
    "INSERT INTO triage (posting_id, state, decided_at) VALUES (1,'applied','now')",
    "UPDATE triage SET state = 'rejected'",
    "DELETE FROM triage",
    "INSERT INTO label (posting_id, rule_id, kind, severity, explain, produced_by,"
    " created_at) VALUES (1,'r','k','warn','e','ai','now')",
    "UPDATE run SET state = 'failed'",
    "INSERT INTO run (started_at, trigger) VALUES ('now','ai')",
    "INSERT INTO triage_event (posting_id, state, at) VALUES (1,'applied','now')",
    "CREATE TABLE sneaky (id INTEGER PRIMARY KEY)",
    "CREATE INDEX sneaky_ix ON posting(title)",
    "CREATE TRIGGER sneaky_tr AFTER INSERT ON ai_state BEGIN SELECT 1; END",
    "CREATE TEMP TABLE sneaky_tmp (id INTEGER PRIMARY KEY)",
    "DROP TABLE tracker_match",
    "DROP INDEX posting_workable",
    "DROP TRIGGER ai_review_never_rewritten",
    "ALTER TABLE ai_review ADD COLUMN sneaky TEXT",
    "ATTACH DATABASE ':memory:' AS other",
    "REINDEX",
    # Measured through this connection before the authorizer refused them: both of
    # these succeeded and persisted for every other connection, while the module
    # docstring said they could not.
    "PRAGMA user_version = 1",
    "PRAGMA journal_mode = DELETE",
    "PRAGMA foreign_keys = OFF",
    "PRAGMA writable_schema = ON",
    # And a DELETE of an attempt, on any row and not only a finished one.
    "DELETE FROM ai_review",
])
def test_a_write_outside_the_three_tables_or_any_ddl_is_refused(world, sql):
    """G2 of ADR-0018. The review cannot touch a run, a posting or a triage
    decision, and cannot change the shape of the database either - and a denial
    raises, so there is no version of this that quietly writes nothing."""
    world.posting(1)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        world.conn.execute(sql)


def test_the_three_tables_are_writable_through_the_same_connection(world):
    """Both directions. A blanket refusal would pass the test above
    and break the feature, so the three tables are proved writable here - including
    the DELETE the lease needs - through the connection that has just refused
    `posting`."""
    world.posting(1)
    with pytest.raises(sqlite3.DatabaseError):
        world.conn.execute("UPDATE posting SET workable = 0 WHERE id = 1")

    store.state_set(world.conn, "baseline", "4", now=NOW)
    assert store.state_get(world.conn, "baseline") == "4"
    assert store.state_get(world.conn, "never-set") is None

    review_id = world.review(1, "ok")
    assert world.count("ai_review") == 1
    assert world.count("ai_input") == 1
    assert store.current(world.conn, 1)["id"] == review_id

    assert store.lease_take(world.conn, "worker", 60, now=NOW) is True
    store.lease_release(world.conn, "worker")
    assert store.state_get(world.conn, store.LEASE_KEY) is None

    # A reading PRAGMA is allowed; only an assignment is refused.
    assert world.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    # And a DELETE on the two tables that have one: the lease above was released by
    # a DELETE, and an `ai_input` row no review references can go too. One a review
    # does reference cannot, and that is the foreign key rather than the
    # authorizer - which is worth knowing before anybody writes pruning.
    orphan = store.store_input(world.conn, "a block no attempt ever used", now=NOW)
    world.conn.execute("DELETE FROM ai_input WHERE hash = ?", (orphan,))
    world.conn.execute("DELETE FROM ai_state")
    world.conn.commit()
    assert store.input_text(world.conn, orphan) is None
    with pytest.raises(sqlite3.IntegrityError):
        world.conn.execute("DELETE FROM ai_input")
    world.conn.rollback()


def test_the_connection_waits_for_a_concurrent_run(world):
    """`db.connect` sets no busy timeout, so the review would fail a run's write
    after the standard library's default. `store.connect` sets 30 s."""
    assert world.conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 30_000


# ---- a finished attempt is never rewritten ---------------------------------------

def test_a_finished_attempt_is_never_rewritten(world):
    """The trigger fires on a hand-written UPDATE and through a plain
    `db.connect()` too, so the guarantee belongs to the database and not to this
    module's WHERE clauses."""
    world.posting(1)
    review_id = world.review(1, "ok")

    with pytest.raises(sqlite3.DatabaseError) as caught:
        store.finish(world.conn, review_id, "unreadable", {}, now=NOW)
    assert "never rewritten" in str(caught.value)

    with pytest.raises(sqlite3.DatabaseError):
        world.conn.execute("UPDATE ai_review SET marks = '{}' WHERE id = ?",
                           (review_id,))
    with pytest.raises(sqlite3.DatabaseError):
        world.raw.execute("UPDATE ai_review SET reply = 'rewritten' WHERE id = ?",
                          (review_id,))
    world.raw.rollback()
    assert world.conn.execute("SELECT reply, marks, outcome FROM ai_review "
                              "WHERE id = ?", (review_id,)).fetchone()[:] \
        == ("{}", "{}", "ok")

    # And a row still open is writable, which is what start() and finish() need.
    open_id = store.request(world.conn, 1, "reader", now=NOW)
    store.start(world.conn, open_id, {"model": "a-model"}, now=NOW)
    store.finish(world.conn, open_id, "timeout", {"error": "took too long"}, now=NOW)
    assert world.conn.execute("SELECT outcome FROM ai_review WHERE id = ?",
                              (open_id,)).fetchone()[0] == "timeout"


def test_a_finished_attempt_cannot_be_replaced_deleted_or_given_another_id(world):
    """The other three ways to rewrite a finished attempt, two of which worked.

    Measured: `INSERT OR REPLACE` naming the row's own id overwrote its marks from
    `{"vero":1}` to `{"falso":1}`, because SQLite implements REPLACE as
    delete-then-insert and no UPDATE trigger fires; and `DELETE` left zero rows. The
    third: `UPDATE OR REPLACE ... SET id = <the finished id>` on an **open**
    row made SQLite delete the finished one to resolve the conflict, and the BEFORE
    UPDATE trigger saw only the open row, whose outcome is allowed to change.
    """
    world.posting(1)
    review_id = world.review(1, "ok")
    forge = ("INSERT OR REPLACE INTO ai_review (id, posting_id, trigger, outcome, "
             "requested_at, marks) VALUES (?,1,'new','ok','n','{\"forged\":1}')")
    with pytest.raises(sqlite3.DatabaseError, match="never replaced"):
        world.conn.execute(forge, (review_id,))
    # A hand-written statement that is refused leaves its transaction open, and
    # with it the write lock - which is why this module's own writers go through
    # `store._write` and this test has to do by hand what they do for themselves.
    world.conn.rollback()
    # The trigger, so a plain connection is refused too.
    with pytest.raises(sqlite3.DatabaseError, match="never replaced"):
        world.raw.execute(forge, (review_id,))
    world.raw.rollback()

    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        world.conn.execute("DELETE FROM ai_review WHERE id = ?", (review_id,))

    open_id = store.request(world.conn, 1, "reader", now=NOW)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        world.conn.execute("UPDATE OR REPLACE ai_review SET id = ? WHERE id = ?",
                           (review_id, open_id))

    # Nothing moved: the row is as finish() left it, and both rows are still there.
    assert world.conn.execute(
        "SELECT marks, reply, outcome FROM ai_review WHERE id = ?",
        (review_id,)).fetchone()[:] == ("{}", "{}", "ok")
    assert world.count("ai_review") == 2


@pytest.mark.parametrize("alias", ["rowid", "_rowid_", "oid"])
def test_a_finished_attempt_cannot_be_given_away_through_a_rowid_alias(world, alias):
    """The same move as `SET id` above, spelled through a rowid alias.

    SQLite reports `rowid`, `_rowid_` and `oid`, in any case, to the authorizer as
    the column "ROWID" and not as "id". Measured while the authorizer refused only
    "id": `UPDATE OR REPLACE ai_review SET rowid = <the finished id>` on an open row
    was accepted, and the finished attempt was deleted to resolve the conflict with
    nothing raised - the open row took its id, still `requested`.
    """
    world.posting(1)
    review_id = world.review(1, "ok")
    open_id = store.request(world.conn, 1, "reader", now=NOW)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        world.conn.execute(f"UPDATE OR REPLACE ai_review SET {alias} = ? WHERE id = ?",
                           (review_id, open_id))

    # Both rows still there, each with its own id and as it was left.
    assert [tuple(row) for row in world.conn.execute(
        "SELECT id, outcome, marks, reply FROM ai_review ORDER BY id")] == [
        (review_id, "ok", "{}", "{}"), (open_id, "requested", None, None)]


def test_a_refused_write_gives_the_lock_back_to_the_run(world):
    """The review must be unable to make a run fail through the database.

    Measured while writing the test above: a write the trigger aborted left this
    module's implicit transaction open, and with it SQLite's write lock, after which
    the run's own connection failed with "database is locked" - a feature that is
    supposed to be optional breaking the daily run. Every writer here gives the lock
    back before raising (`store._write`).
    """
    world.posting(1)
    review_id = world.review(1, "ok")
    with pytest.raises(sqlite3.DatabaseError, match="never rewritten"):
        store.finish(world.conn, review_id, "unreadable", {}, now=NOW)
    assert world.conn.in_transaction is False

    # And the run's connection can still write, which is the point of the above.
    world.raw.execute("UPDATE posting SET title = 'renamed' WHERE id = 1")
    world.raw.commit()
    assert world.stored(1)[0] == "renamed"


def test_the_cascade_from_posting_still_deletes_its_reviews(world):
    """There is deliberately no BEFORE DELETE trigger: it would fire on the
    `ON DELETE CASCADE` from `posting` through the run's own connection and stop the
    run deleting a posting, which is not the review's business to prevent. A review
    of a posting that no longer exists is evidence of nothing."""
    world.posting(1)
    world.review(1, "ok")
    assert world.count("ai_review") == 1
    world.raw.execute("DELETE FROM posting WHERE id = 1")
    world.raw.commit()
    assert world.count("ai_review") == 0


def test_only_an_attempts_own_columns_can_be_written(world):
    """The field whitelist: a caller cannot set `outcome`, `posting_id` or a column
    that does not exist, and a name is refused by name rather than interpolated into
    SQL."""
    world.posting(1)
    review_id = store.request(world.conn, 1, "reader", now=NOW)
    for fields in ({"outcome": "ok"}, {"posting_id": 2}, {"id": 9},
                   {"requested_at": "now"}, {"nonsense": 1}):
        with pytest.raises(ValueError):
            store.start(world.conn, review_id, fields, now=NOW)
    with pytest.raises(ValueError):
        store.request(world.conn, 1, "whenever", now=NOW)
    with pytest.raises(ValueError):
        store.finish(world.conn, review_id, "running", {}, now=NOW)
    with pytest.raises(ValueError):
        store.start(world.conn, 9999, {}, now=NOW)
    with pytest.raises(ValueError):
        store.finish(world.conn, 9999, "ok", {}, now=NOW)
    # None of that moved the row.
    assert world.conn.execute("SELECT outcome, posting_id FROM ai_review WHERE id = ?",
                              (review_id,)).fetchone()[:] == ("requested", 1)


# ---- `ai_input`, content-addressed -----------------------------------------------

def test_ai_input_holds_one_row_per_distinct_block(world):
    """One row per block as sent, not one per attempt: three attempts
    on the same advert share a row, and a changed advert adds one."""
    world.posting(1, text=H0)
    for _ in range(3):
        world.review(1, "timeout")
    assert world.count("ai_review") == 3
    assert world.count("ai_input") == 1

    world.retext(1, H1)
    world.review(1, "ok", request_hash="rq2")
    assert world.count("ai_input") == 2
    assert world.conn.execute(
        "SELECT count(DISTINCT input_hash) FROM ai_review").fetchone()[0] == 2


def test_input_text_returns_the_bytes_the_model_saw_after_a_reread(world):
    """Why `ai_input` exists at all. `reread-text` overwrites `posting_text` in
    place, so the posting's stored words are no longer the ones the model was given
    - and a quotation rechecked against the new words would either fail though the
    model copied correctly, or pass though it did not."""
    world.posting(1, text=H0)
    world.review(1, "ok")
    world.retext(1, H1)

    digest = world.conn.execute("SELECT input_hash FROM ai_review").fetchone()[0]
    sent = store.input_text(world.conn, digest)
    assert H0 in sent                      # the words the model actually saw
    assert H1 not in sent
    assert world.stored(1)[2] == H1        # while the posting now holds other words
    assert store.input_text(world.conn, "not-a-hash-anybody-stored") is None


def test_latest_ok_is_the_stale_row_the_page_tags(world):
    """`latest_ok` is the row the review page shows tagged "stale, text changed since",
    and it is deliberately **not** `current()`: in the H0 -> H1 -> H0 case it is the
    review of H1 while the stored text is H0 again. Filter it by `uncut_hash` and it
    becomes `current()`, and the stale row - the only sign the page has that a
    review no longer covers the words on screen - disappears."""
    world.posting(1, text=H0)
    first = world.review(1, "ok")
    # Text unchanged: the two agree, which is the common case.
    assert store.latest_ok(world.conn, 1)["id"] == first
    assert store.current(world.conn, 1)["id"] == first

    world.retext(1, H1)
    second = world.review(1, "ok", request_hash="rq2")
    world.retext(1, H0)
    assert store.latest_ok(world.conn, 1)["id"] == second
    assert store.current(world.conn, 1)["id"] == first

    world.posting(2, text=H0)
    assert store.latest_ok(world.conn, 2) is None
    world.review(2, "timeout")
    assert store.latest_ok(world.conn, 2) is None   # a failure is not a review


def test_store_input_keys_the_block_by_the_hash_the_request_carries(world):
    """`ai_review.input_hash` references `ai_input.hash`, so the two must be the one
    value: the hash of the block **as sent**, computed in one place."""
    advert = prompt.advert_block("Engineer", "Dublin", LONG, ORIGIN, 200)
    req = prompt.build(advert, BRIEF, CRITERIA)
    digest = store.store_input(world.conn, req.advert.block, now=NOW)
    assert digest == req.input_hash
    assert digest != req.uncut_hash          # the block was cut: two hashes, not one
    assert world.conn.execute("SELECT text FROM ai_input WHERE hash = ?",
                              (digest,)).fetchone()[0] == req.advert.block


# ---- attempts: the split the retry policy rests on -------------------------------

def test_an_endpoint_failure_consumes_no_attempt_and_a_posting_failure_one(world):
    """An unreachable model has said nothing about the advert; a
    reply that could not be read has. And the count is per `request_hash`."""
    world.posting(1)
    for outcome in store.ENDPOINT_FAILURES:
        world.review(1, outcome, request_hash="rq1")
    assert store.attempts(world.conn, 1, "rq1") == 0

    for index, outcome in enumerate(store.POSTING_FAILURES, start=1):
        world.review(1, outcome, request_hash="rq1")
        assert store.attempts(world.conn, 1, "rq1") == index

    world.review(1, "timeout", request_hash="rq2")
    assert store.attempts(world.conn, 1, "rq2") == 1
    assert store.attempts(world.conn, 1, "rq1") == len(store.POSTING_FAILURES)
    assert store.attempts(world.conn, 1, "never-asked") == 0


# ---- the lease -------------------------------------------------------------------

def test_the_lease_is_held_until_it_expires(world):
    """One model call at a time; an expired lease is takeable,
    because a process killed holding it must not stop the feature for ever; and a
    release by anybody but the holder does nothing."""
    assert store.lease_take(world.conn, "worker-a", 60,
                            now="2026-12-01T10:00:00+00:00") is True
    assert store.lease_take(world.conn, "worker-b", 60,
                            now="2026-12-01T10:00:30+00:00") is False
    # The holder renews its own.
    assert store.lease_take(world.conn, "worker-a", 60,
                            now="2026-12-01T10:00:30+00:00") is True
    # A release by somebody else is not a release.
    store.lease_release(world.conn, "worker-b")
    assert store.lease_take(world.conn, "worker-b", 60,
                            now="2026-12-01T10:00:40+00:00") is False
    # Expired: takeable.
    assert store.lease_take(world.conn, "worker-b", 60,
                            now="2026-12-01T10:05:00+00:00") is True
    store.lease_release(world.conn, "worker-b")
    assert store.state_get(world.conn, store.LEASE_KEY) is None
    assert store.lease_take(world.conn, "worker-a", 60,
                            now="2026-12-01T10:05:01+00:00") is True


def test_two_holders_cannot_both_take_the_lease(tmp_path):
    """The test that matters for a lease is not a sequential one.

    The lease exists to allow one model call at a time between the worker thread and
    the page's button, which run in **one process with a connection each**. So this
    releases a second take inside the first one's gap between its read and its
    write: `store.state_get` is patched for the duration to start a second taker, in
    a thread with its own connection, at exactly that moment - a simulation of the
    interleaving, deterministic rather than a race the suite would lose most of the
    time. What it simulates is real: measured before `lease_take` became one
    transaction, **both takes returned True** and the first holder's lease was
    silently overwritten.

    Now the second taker blocks on SQLite's write lock until the first commits, then
    reads it and loses. It is the second that loses, and it knows it has.
    """
    path = tmp_path / "vedetta.db"
    db_mod.connect(path).close()
    first = store.connect(path)
    original = store.state_get
    outcome = {}
    ready, go = threading.Event(), threading.Event()

    def take_second():
        # Its own connection, opened in its own thread: sqlite3 refuses a
        # connection used from another thread, which is also why the worker must
        # call store.connect inside its own thread.
        second = store.connect(path)
        try:
            ready.set()
            go.wait(10)
            outcome["second"] = store.lease_take(second, "worker-B", 60, now=NOW)
        finally:
            second.close()

    thread = threading.Thread(target=take_second)
    thread.start()
    ready.wait(10)

    def barrier(conn, key):
        value = original(conn, key)
        if conn is first and not go.is_set():
            go.set()
            # It is now entering lease_take, where it blocks on the write lock
            # this transaction holds. The pause only makes that the likely order
            # rather than the certain one: whether it blocks there or arrives
            # after the commit, it must come away with False.
            time.sleep(0.2)
        return value

    store.state_get = barrier
    try:
        outcome["first"] = store.lease_take(first, "worker-A", 60, now=NOW)
    finally:
        store.state_get = original
    thread.join(60)

    try:
        assert outcome == {"first": True, "second": False}
        held = json.loads(store.state_get(first, store.LEASE_KEY))
        assert held["holder"] == "worker-A"
    finally:
        first.close()


@pytest.mark.parametrize("junk", [
    "5", "[]", "not json at all", '{"holder":"x"}',
    '{"holder":"x","until":"garbage"}',
])
def test_a_lease_that_cannot_be_read_belongs_to_nobody(world, junk):
    """`lease_take` treated every one of these as free while `lease_release` raised
    `AttributeError` on the same value - two readers of one field, disagreeing. One
    reader now: a lease nobody can read is released by nobody and taken by anybody,
    which is the behaviour that cannot wedge the feature."""
    store.state_set(world.conn, store.LEASE_KEY, junk, now=NOW)
    store.lease_release(world.conn, "nobody-in-particular")
    assert store.state_get(world.conn, store.LEASE_KEY) == junk

    assert store.lease_take(world.conn, "worker", 60, now=NOW) is True
    store.lease_release(world.conn, "worker")
    assert store.state_get(world.conn, store.LEASE_KEY) is None


# ---- `current()` is the review of the text that is stored now --------------------

def test_current_is_the_review_of_the_text_stored_now(world):
    """Re-read a text to H1 and back to H0: the latest `ok` row is
    the review of H1, and showing it would be showing a review of words that are no
    longer there."""
    world.posting(1, text=H0)
    world.posting(2, text=H0)
    first = world.review(1, "ok")
    assert store.current(world.conn, 1)["id"] == first

    world.retext(1, H1)
    world.retext(2, H1)
    second = world.review(1, "ok", request_hash="rq2")
    only_h1 = world.review(2, "ok", request_hash="rq2")
    assert store.current(world.conn, 1)["id"] == second
    assert store.current(world.conn, 2)["id"] == only_h1

    world.retext(1, H0)
    world.retext(2, H0)
    # Posting 1 has a review of H0; posting 2 has only the review of H1.
    assert store.current(world.conn, 1)["id"] == first
    assert store.current(world.conn, 2) is None
    assert store.current(world.conn, 999) is None


# ---- the candidate query ---------------------------------------------------------

def test_a_crashed_runs_postings_become_eligible_after_the_next_finished_run(world):
    """A crashed run stays `running`, so it is not the latest finished
    or failed run and its postings are not yet in bounds; the next finished run
    brings them in. This is the upper half of the `first_seen_run` bound."""
    world.posting(1, first_seen_run=7)
    assert store.candidates(world.conn, baseline=5, latest_run=6, limit=40) == []
    assert store.candidates(world.conn, baseline=5, latest_run=8, limit=40) == [1]


def test_a_posting_from_before_the_baseline_is_not_automatic(world):
    """The lower half of the same bound: enabling the review must not start hours of
    work on the whole history. An unknown bound selects nothing either."""
    world.posting(1, first_seen_run=1)
    world.posting(2, first_seen_run=6)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [2]
    assert store.candidates(world.conn, baseline=None, latest_run=9, limit=40) == []
    assert store.candidates(world.conn, baseline=5, latest_run=None, limit=40) == []


def test_a_reread_posting_from_before_the_baseline_is_eligible_once(world):
    """Both halves of clause (b). It catches a text changed outside any run,
    whatever its `first_seen_run` - and once it has been re-reviewed it stops being
    a candidate, which a clause that only compared the current hash with an earlier
    `ok` row would get wrong: the old `ok` row survives for ever, because a finished
    row is never rewritten."""
    world.posting(1, first_seen_run=1, text=H0)
    world.review(1, "ok")
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []

    world.retext(1, H1)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]

    world.review(1, "ok", request_hash="rq2")
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []
    assert world.conn.execute(
        "SELECT count(*) FROM ai_review WHERE outcome = 'ok'").fetchone()[0] == 2


def test_a_text_changed_back_to_one_already_reviewed_is_not_sent_again(world):
    """The other half of clause (b), and the only place that half bites.

    The test above covers the re-reviewed posting; this covers the posting whose
    text went to H1 and back to H0. Its **latest** `ok` row is the review of H1 while
    the stored text is H0 again, so "the latest differs from the current" is true -
    and there is already an `ok` review of exactly these words. Without the second
    half the posting would be re-sent on every cycle. For the re-reviewed posting,
    naming the **latest** row has already closed that defect on its own; this is the
    case where only the second half does.
    """
    world.posting(1, first_seen_run=1, text=H0)
    world.review(1, "ok")
    world.retext(1, H1)
    world.review(1, "ok", request_hash="rq2")
    world.retext(1, H0)
    assert store.current(world.conn, 1) is not None
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []
    assert store.coverage(world.conn)["reviewed"] == 1


def test_a_reviewed_new_posting_is_not_sent_again_on_the_next_cycle(world):
    """The same half, in clause (a), where it is load-bearing on its own: a new
    posting stays inside the run bounds for ever, so without it every posting
    already reviewed would be sent again on every cycle - burning the daily cap and
    pushing the genuinely new work into later days."""
    world.posting(1, first_seen_run=7, text=H0)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]
    world.review(1, "ok")
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []


def test_a_posting_with_its_attempts_spent_is_no_candidate_under_either_clause(world):
    """Without this, a posting that has used up its attempts has no `ok` row at
    all, so clause (a) selects it on every cycle for ever - and clause (b) would do
    the same for a re-read one. The last two assertions are the other half
    (ADR-0018, A2): a configuration edit gives the next request a new
    `request_hash` and must **not** re-arm a posting that had given up."""
    world.posting(1, first_seen_run=7, text=H0)
    for _ in range(store.MAX_ATTEMPTS):
        world.review(1, "unreadable")
    assert store.attempts(world.conn, 1, "rq1") == store.MAX_ATTEMPTS
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []

    world.posting(2, first_seen_run=1, text=H0)
    world.review(2, "ok")
    world.retext(2, H1)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [2]
    for _ in range(store.MAX_ATTEMPTS):
        world.review(2, "timeout", request_hash="rq2")
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []

    assert store.attempts(world.conn, 1, "after-the-edit") == 0
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []


def test_a_posting_that_fails_once_per_text_is_never_retired(world):
    """Three failures, never two on one text, and it must stay reviewable.

    Measured on the first version of this rule, which counted the worst run of
    failures over every `request_hash` ever recorded: one timeout and one `ok` on
    each of three texts retired the posting for ever. Silently - it sat in `stale`,
    with no error and no way back.
    """
    world.posting(1, first_seen_run=1, text=H0)
    for index, text in enumerate((H0, H1, H2)):
        if index:
            world.retext(1, text)
        world.review(1, "timeout", request_hash=f"rq{index}")
        world.review(1, "ok", request_hash=f"rq{index}")

    world.retext(1, H3)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]
    coverage = store.coverage(world.conn)
    assert coverage["failed"] == 0
    assert coverage["stale"] == 1


def test_a_cure_by_hand_clears_the_attempts_it_cured(world):
    """Three timeouts, then the reader asks by hand and it **succeeds**.

    Also measured on the first rule: the cure worked and the posting stayed retired,
    so the next re-read could not bring it back and the button had no lasting
    effect. A success says the posting is readable; what came before it is spent
    history. A configuration edit still re-arms nothing, and
    `test_a_posting_with_its_attempts_spent_is_no_candidate_under_either_clause`
    proves it: a posting that has never succeeded stays spent whatever the next
    `request_hash`.
    """
    world.posting(1, first_seen_run=1, text=H0)
    for _ in range(store.MAX_ATTEMPTS):
        world.review(1, "timeout")
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []
    assert store.coverage(world.conn)["failed"] == 1

    world.review(1, "ok", trigger="reader")
    assert store.coverage(world.conn)["reviewed"] == 1

    world.retext(1, H1)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]
    assert store.coverage(world.conn)["failed"] == 0


def test_the_run_bounds_exclude_the_baseline_and_include_the_latest_run(world):
    """Both bounds, at the only values where an off-by-one shows.

    Neither was pinned by any test until this one: `baseline <=` and
    `< latest_run` each left the suite green. They are not cosmetic. The first
    makes every posting first seen in the baseline run a candidate at once, and the
    measured precedent for "at once" in this project is 483 workable postings from
    two enrolments; the second holds back the postings of the run that has just
    finished, against the constraint that a new posting is reviewed immediately.
    """
    world.posting(1, first_seen_run=5)   # exactly the baseline: already accounted for
    world.posting(2, first_seen_run=9)   # exactly the latest run: new work
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [2]


def test_a_posting_already_requested_or_running_is_not_selected_again(world):
    """The exclusion that stops the worker opening a second request for a posting
    the reader has just queued by hand - and an endpoint failure, consuming no
    attempt, puts it back."""
    world.posting(1, first_seen_run=7)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]

    review_id = store.request(world.conn, 1, "reader", now=NOW)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []
    store.start(world.conn, review_id, {"request_hash": "rq1"}, now=NOW)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []

    store.finish(world.conn, review_id, "unreachable", {"error": "refused"}, now=NOW)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]


def test_only_open_workable_postings_are_candidates(world):
    """`closed_run IS NULL AND workable = 1`: the review never spends a call on a
    posting the reader cannot take or that is gone from the board."""
    world.posting(1, first_seen_run=7)
    world.posting(2, first_seen_run=7, workable=0)
    world.posting(3, first_seen_run=7, closed_run=8)
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == [1]


def test_new_postings_come_first_and_the_limit_bounds_the_list(world):
    """A new posting must be reviewed at once, so a backlog of changed texts cannot
    push it into later days: clause (a)'s postings come before clause (b)'s, and
    `limit` is what the daily cap is spent through."""
    for pid in (1, 2, 3):                       # changed texts, old postings
        world.posting(pid, first_seen_run=1, text=H0)
        world.review(pid, "ok")
        world.retext(pid, H1)
    world.posting(7, first_seen_run=7)          # one new posting
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) \
        == [7, 1, 2, 3]
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=1) == [7]
    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=0) == []
    with pytest.raises(ValueError):
        store.candidates(world.conn, baseline=5, latest_run=9, limit=-1)


# ---- the two hashes --------------------------------------------------------------

@pytest.mark.parametrize("limit", [200, 2000, 100_000])
def test_changing_max_advert_chars_makes_nothing_a_candidate(world, limit):
    """The advert is 15,000 characters, so
    the block **as sent** differs at every one of these limits while the stored text
    does not move at all. Eligibility, staleness and coverage read `uncut_hash`; read
    `input_hash` there instead and every advert longer than any limit the reader has
    ever set becomes an automatic candidate for ever - a re-review of hundreds of
    postings caused by an edit to a number."""
    world.posting(1, first_seen_run=7, text=LONG)
    world.review(1, "ok", limit=limit)

    assert store.candidates(world.conn, baseline=5, latest_run=9, limit=40) == []
    assert store.current(world.conn, 1) is not None
    assert store.coverage(world.conn)["reviewed"] == 1

    # The stored hash is the same whatever limit the request used: that is what
    # makes the three assertions above true at every limit, and the reason the two
    # hashes are not one.
    title, location, text, origin = world.stored(1)
    assert world.conn.execute("SELECT uncut_hash FROM ai_review").fetchone()[0] \
        == expected_hash(title, location, text, origin, 100_000) \
        == expected_hash(title, location, text, origin, 10)


# ---- coverage --------------------------------------------------------------------

def test_the_coverage_buckets_partition_the_facets_population(world):
    """Coverage, tied to `facets` by **which postings**, not how many.

    Counts were not enough and that was measured: adding `p.dup_of IS NULL` to
    `facets._clauses` - the facet query drifting away from the review's own two
    conditions, which is exactly what the module docstring promises this test
    catches - left the old version green, because no fixture had a `dup_of` posting
    and the two populations stayed the same size by accident. On the production copy
    88 of 388 open workable postings have `dup_of` set, so that column is not a
    hypothetical.

    So the assertion is on **id sets**: the postings `coverage` walks against the
    postings `facets.page` returns for the default `Selection()`. It reaches for
    `store._population` deliberately - `coverage` returns counts, and the claim
    being tested is about the set it counted - and the fixture carries a posting
    with every other column the default selection could ever grow a clause about.

    Both are read through the review's own connection, which also proves the
    authorizer lets the whole facet query read. `in_flight` may overlap any bucket
    and is not part of the partition: the reader can ask again for a posting that
    already has a review.
    """
    # reviewed
    world.posting(1, first_seen_run=7, text=H0)
    world.review(1, "ok")
    # stale: reviewed once, text changed since
    world.posting(2, first_seen_run=7, text=H0)
    world.review(2, "ok")
    world.retext(2, H1)
    # failed: attempts spent, no `ok` row at all
    world.posting(3, first_seen_run=7, text=H0)
    for _ in range(store.MAX_ATTEMPTS):
        world.review(3, "cut_off")
    # waiting
    world.posting(4, first_seen_run=7, text=H0)
    # waiting, and in flight
    world.posting(5, first_seen_run=7, text=H0)
    store.request(world.conn, 5, "backlog", now=NOW)
    # reviewed, and in flight: the reader asked again
    world.posting(6, first_seen_run=7, text=H0)
    world.review(6, "ok")
    store.request(world.conn, 6, "reader", now=NOW)
    # outside the population entirely
    world.posting(7, first_seen_run=7, workable=0)
    world.posting(8, first_seen_run=7, closed_run=9)
    # and a posting with no stored text at all: title-only, still counted
    world.posting(9, first_seen_run=7, text=None)
    # A duplicate of posting 1, and carrying every other thing the default
    # `Selection()` leaves unfiltered today: a pipeline flag, a working pattern, a
    # publication date, a triage decision, a label, a place and a skill. If `facets`
    # ever filters on one of them, this posting leaves its population and the id
    # sets below stop matching.
    world.posting(10, first_seen_run=7, text=H0, dup_of=1, is_pipeline=1,
                  is_remote=1, is_hybrid=1, published_at="2026-01-01")
    world.raw.execute("INSERT INTO triage (posting_id, state, decided_at) "
                      "VALUES (10,'applied',?)", (NOW,))
    world.raw.execute(
        "INSERT INTO label (posting_id, rule_id, kind, severity, explain, "
        "produced_by, created_at) VALUES (10,'years','gate','blocking','x','rules',?)",
        (NOW,))
    world.raw.execute("INSERT INTO posting_place (posting_id, place) "
                      "VALUES (10,'Dublin')")
    world.raw.execute("INSERT INTO posting_skill (posting_id, term, have) "
                      "VALUES (10,'python',1)")
    world.raw.commit()

    walked = {record["id"] for record in store._population(world.conn)}
    shown = {row["id"] for row in facets.page(world.conn, facets.Selection(),
                                              limit=1000)}
    assert walked == shown == {1, 2, 3, 4, 5, 6, 9, 10}

    got = store.coverage(world.conn)
    # The partition first, so that a posting falling out of every bucket - or into
    # two - is what this fails on, and not the exact counts below.
    total = facets.total(world.conn, facets.Selection())
    assert total == len(shown) == 8
    assert got["reviewed"] + got["stale"] + got["failed"] + got["waiting"] == total
    assert got == {"reviewed": 2, "stale": 1, "failed": 1, "waiting": 4,
                   "in_flight": 2}


def test_coverage_of_an_empty_population_is_zero_and_still_partitions(world):
    assert store.coverage(world.conn) == {
        "reviewed": 0, "stale": 0, "failed": 0, "waiting": 0, "in_flight": 0}
    assert facets.total(world.conn, facets.Selection()) == 0
