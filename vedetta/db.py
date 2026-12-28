"""SQLite schema and access.

The schema is the one designed in docs/data-model.md. Two properties are enforced
here rather than left to discipline:

* a source with no ``verified_on`` can never be polled, because enrolment is a
  human act (two independent discovery sources have each returned a different
  company than the one asked for);
* every poll writes a row, including on failure, so that silence is impossible.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS employer (
  id            INTEGER PRIMARY KEY,
  key           TEXT NOT NULL UNIQUE,
  display_name  TEXT NOT NULL,
  channel       TEXT NOT NULL DEFAULT 'default',
  homepage      TEXT,
  careers_url   TEXT,
  enabled       INTEGER NOT NULL DEFAULT 1,
  notes         TEXT
);

CREATE TABLE IF NOT EXISTS source (
  id              INTEGER PRIMARY KEY,
  employer_id     INTEGER NOT NULL REFERENCES employer(id) ON DELETE CASCADE,
  platform        TEXT NOT NULL,
  identifier      TEXT NOT NULL,
  endpoint        TEXT,
  job_url_pattern TEXT,
  job_url_exclude TEXT,
  discovered_by   TEXT NOT NULL DEFAULT 'config',
  evidence        TEXT,
  verified_on     TEXT,
  verified_note   TEXT,
  enabled         INTEGER NOT NULL DEFAULT 1,
  health          TEXT NOT NULL DEFAULT 'unknown',
  -- JSON object: the parameters the source's adapter declares (Adapter.params) that
  -- have no column of their own. Written by config.sync_watchlist, spread back into
  -- the source dict by source_dict() below. NULL when there are none.
  params          TEXT,
  UNIQUE (employer_id, platform, identifier)
);

CREATE TABLE IF NOT EXISTS run (
  id           INTEGER PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  trigger      TEXT NOT NULL DEFAULT 'manual',
  seeding      INTEGER NOT NULL DEFAULT 0,
  digest_sent  INTEGER NOT NULL DEFAULT 0,
  -- running | finished | failed. A run started from the interface happens in a
  -- background thread, so the page that started it needs a way to ask how it is
  -- going instead of waiting minutes for an HTTP response.
  state        TEXT NOT NULL DEFAULT 'finished',
  -- Touched as the run works. A `running` row whose heartbeat has gone cold means
  -- the process died mid-run, which is a different thing from still working and has
  -- to look different.
  heartbeat_at TEXT,
  error        TEXT
);

-- What a run is doing, appended as it goes. A count of finished sources answers
-- "how far along", but not "what is it doing now" - and on a source with 465 detail
-- pages to read, that is the only question worth asking.
CREATE TABLE IF NOT EXISTS run_event (
  id     INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  at     TEXT NOT NULL,
  kind   TEXT NOT NULL,            -- source | progress | note | error
  detail TEXT NOT NULL,
  done   INTEGER,                  -- for progress: items completed
  total  INTEGER                   -- for progress: items expected, when known
);
CREATE INDEX IF NOT EXISTS run_event_run ON run_event(run_id, id);

CREATE TABLE IF NOT EXISTS source_poll (
  id          INTEGER PRIMARY KEY,
  run_id      INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  source_id   INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  -- ok | empty | partial | error. `partial` means the platform answered and the
  -- postings are usable, but the listing was demonstrably incomplete (a large board
  -- that changed while being paginated) or adverts were left unread past the detail
  -- budget. Apart from `error`: a failure notice that is usually nothing teaches the
  -- reader to skip them; from `ok`: nothing may close on an incomplete listing.
  outcome     TEXT NOT NULL,
  http_status INTEGER,
  item_count  INTEGER,
  duration_ms INTEGER,
  error       TEXT,
  -- Something survivable worth saying. `error` stays reserved for why a poll failed,
  -- so the two are never confused by a reader or by a query.
  note        TEXT,
  UNIQUE (run_id, source_id)
);

CREATE TABLE IF NOT EXISTS posting (
  id             INTEGER PRIMARY KEY,
  employer_id    INTEGER NOT NULL REFERENCES employer(id) ON DELETE CASCADE,
  title          TEXT NOT NULL,
  title_norm     TEXT NOT NULL,
  location       TEXT,
  location_norm  TEXT,
  url            TEXT,
  published_at   TEXT,
  first_seen_run INTEGER NOT NULL REFERENCES run(id),
  last_seen_run  INTEGER NOT NULL REFERENCES run(id),
  closed_run     INTEGER REFERENCES run(id),
  is_pipeline    INTEGER,
  dup_of         INTEGER REFERENCES posting(id),
  -- Workability per the reader's profile. 0 means folded out of the default view,
  -- never deleted: the count is always shown and one click reveals them.
  workable       INTEGER NOT NULL DEFAULT 1,
  blocked_by     TEXT,
  is_remote      INTEGER NOT NULL DEFAULT 0,
  is_hybrid      INTEGER NOT NULL DEFAULT 0,
  -- The adapter's payload, in each platform's own shape. Readable JSON or absent:
  -- '{}' means the adapter had nothing to give. A cut cell, text stopped mid-value,
  -- can only predate the removal of the 200,000-character bound in run.reconcile:
  -- the run cannot produce one. A reader must treat a falsy value as unreadable
  -- without handing it to json.loads, because json.loads(None) raises TypeError,
  -- which an `except ValueError` does not catch. The guard that does this is in
  -- backfill.greenhouse_text: `json.loads(raw) if raw else None`.
  raw            TEXT
);
CREATE INDEX IF NOT EXISTS posting_recon
  ON posting(employer_id, title_norm, location_norm);
CREATE INDEX IF NOT EXISTS posting_workable
  ON posting(workable, closed_run, id);
-- The postings each run saw first, which `digest/status.py` counts for every run.
CREATE INDEX IF NOT EXISTS posting_first_seen ON posting(first_seen_run);

-- Every change the no-route rule makes to posting.closed_run, in either direction:
-- one row each, appended, never rewritten (vedetta/noroute.py, ADR-0022).
CREATE TABLE IF NOT EXISTS no_route_event (
  id          INTEGER PRIMARY KEY,
  run_id      INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  posting_id  INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  employer_id INTEGER NOT NULL REFERENCES employer(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL,   -- ended | restored
  why         TEXT NOT NULL,   -- ended: no enabled and verified source | employer switched off
                               -- restored: route back | rule switched off
  anchor_run  INTEGER,         -- ended only: the last poll, where the clock started
  run_days    INTEGER          -- ended only: the run days counted
);
CREATE INDEX IF NOT EXISTS no_route_event_posting ON no_route_event(posting_id, run_id);
CREATE INDEX IF NOT EXISTS no_route_event_run ON no_route_event(run_id);

-- One row per employer listed in TO BE ENDED by a scheduled run, written by the end step
-- (vedetta/noroute.py, ADR-0022). The no-route wait counts the distinct dates of these rows.
CREATE TABLE IF NOT EXISTS no_route_notice (
  run_id      INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  employer_id INTEGER NOT NULL REFERENCES employer(id) ON DELETE CASCADE,
  anchor_run  INTEGER,         -- the anchor when the notice was written
  open_count  INTEGER NOT NULL, -- open postings of the employer when the notice was written
  PRIMARY KEY (run_id, employer_id)
);

-- Every digest text `dispatch` composed, kept as composed, with what was done with it
-- (vedetta/digest/dispatch.py). Written after the delivery step, never before it, so a
-- row never claims an outcome that did not happen. `sent_at` is set only once a
-- delivery is recorded: after the SMTP send, or by `vedetta outbox --sent N`.
CREATE TABLE IF NOT EXISTS digest_text (
  id          INTEGER PRIMARY KEY,
  run_id      INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  composed_at TEXT NOT NULL,   -- UTC ISO stamp
  action      TEXT NOT NULL,   -- skipped | queued | sent | unsendable
  rebuilt     INTEGER NOT NULL DEFAULT 0, -- 1 for a digest rebuilt by `vedetta digest --run`
  subject     TEXT NOT NULL,
  body        TEXT NOT NULL,
  sent_at     TEXT             -- UTC ISO stamp of the recorded delivery, NULL until then
);
CREATE INDEX IF NOT EXISTS digest_text_run ON digest_text(run_id, id);

-- The text the rule engine read when the posting was first seen, kept whole, so a
-- relabel judges the same words again. Its own table and not a column of `posting`:
-- a new table needs no entry in MIGRATIONS, and a missing row is the explicit sign
-- "never stored", which relabel treats differently (run.relabel). A table, not
-- `raw`, because `raw` is each platform's own shape.
-- origin: first-sight | title-fallback | backfill-greenhouse | late-read.
CREATE TABLE IF NOT EXISTS posting_text (
  posting_id INTEGER PRIMARY KEY REFERENCES posting(id) ON DELETE CASCADE,
  text       TEXT NOT NULL,
  origin     TEXT NOT NULL,
  stored_at  TEXT NOT NULL
);

-- One row per place mentioned by a posting. A free-text location column cannot be
-- faceted, and a posting routinely names several places.
CREATE TABLE IF NOT EXISTS posting_place (
  posting_id INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  place      TEXT NOT NULL,
  PRIMARY KEY (posting_id, place)
);
CREATE INDEX IF NOT EXISTS posting_place_place ON posting_place(place);

-- Which place is inside which, and which spellings are one place. Derived from the
-- postings by placetree.rebuild and rewritten whenever the places are, so it can
-- never describe a set of places that no longer exists.
--
-- A table rather than a computation inside the filter query, for two reasons: the
-- location facet has to expand a country into its cities on every page load, and a
-- reader who wonders why Dublin sits under Ireland can look.
CREATE TABLE IF NOT EXISTS place_meta (
  place  TEXT PRIMARY KEY,          -- as stored in posting_place
  canon  TEXT NOT NULL,             -- one name per place, for the filter list
  parent TEXT,                      -- the country it is in, when that is known
  kind   TEXT NOT NULL              -- region | country | place
);
CREATE INDEX IF NOT EXISTS place_meta_parent ON place_meta(parent);
CREATE INDEX IF NOT EXISTS place_meta_canon ON place_meta(canon);

CREATE TABLE IF NOT EXISTS sighting (
  id           INTEGER PRIMARY KEY,
  run_id       INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
  source_id    INTEGER NOT NULL REFERENCES source(id) ON DELETE CASCADE,
  posting_id   INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  platform_key TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  UNIQUE (run_id, source_id, platform_key)
);
CREATE INDEX IF NOT EXISTS sighting_key ON sighting(source_id, platform_key);
-- A posting's sightings: the platform a rebuilt digest names (`digest/rebuild.py`),
-- a source's history (`boundary.py`) and the API's `posting`. Like every index here
-- it needs no entry in MIGRATIONS: IF NOT EXISTS builds it on the first connect() of
-- a database that lacks it, which holds the write lock while it does.
CREATE INDEX IF NOT EXISTS sighting_posting ON sighting(posting_id);

-- Technologies a posting names, split by whether the reader claims them. Stored
-- rather than computed on the fly so the terms can be filtered on, which turns a
-- read-only observation into a way to find work.
CREATE TABLE IF NOT EXISTS posting_skill (
  posting_id INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  term       TEXT NOT NULL,
  have       INTEGER NOT NULL,
  PRIMARY KEY (posting_id, term)
);
CREATE INDEX IF NOT EXISTS posting_skill_term ON posting_skill(term, have);

CREATE TABLE IF NOT EXISTS label (
  id          INTEGER PRIMARY KEY,
  posting_id  INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  rule_id     TEXT NOT NULL,
  kind        TEXT NOT NULL,
  severity    TEXT NOT NULL,
  value       TEXT,
  explain     TEXT NOT NULL,
  produced_by TEXT NOT NULL,
  confidence  REAL,
  created_at  TEXT NOT NULL,
  UNIQUE (posting_id, rule_id, produced_by)
);

CREATE TABLE IF NOT EXISTS triage (
  posting_id INTEGER PRIMARY KEY REFERENCES posting(id) ON DELETE CASCADE,
  state      TEXT NOT NULL,
  note       TEXT,
  decided_at TEXT NOT NULL
);

-- Every stage change, appended and never collapsed. Moving back a stage is
-- information, and so is having cleared one: deleting either would quietly rewrite
-- the record of a search.
CREATE TABLE IF NOT EXISTS triage_event (
  id         INTEGER PRIMARY KEY,
  posting_id INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  state      TEXT NOT NULL,
  note       TEXT,
  at         TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT 'human'
);
CREATE INDEX IF NOT EXISTS triage_event_posting ON triage_event(posting_id, id);

CREATE TABLE IF NOT EXISTS tracker_entry (
  id            INTEGER PRIMARY KEY,
  source_file   TEXT NOT NULL,
  employer_name TEXT NOT NULL,
  role          TEXT,
  status        TEXT,
  applied_on    TEXT,
  imported_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracker_match (
  posting_id       INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  tracker_entry_id INTEGER NOT NULL REFERENCES tracker_entry(id) ON DELETE CASCADE,
  confidence       REAL NOT NULL,
  PRIMARY KEY (posting_id, tracker_entry_id)
);

-- The optional AI review (ADR-0018), kept in three tables of its own and written
-- only through vedetta/review/store.py, whose connection carries an authorizer that
-- refuses a write to anything else. Nothing above this line changes: these are new
-- tables, and CREATE TABLE IF NOT EXISTS creates them on a database that already
-- exists as readily as on an empty one. That is also why none of them appears in
-- MIGRATIONS below - MIGRATIONS exists for a new COLUMN on a table that is already
-- there, which IF NOT EXISTS would silently skip.

-- One row per attempt, failures included: an attempt with no row would be silence.
CREATE TABLE IF NOT EXISTS ai_review (
  id INTEGER PRIMARY KEY,
  posting_id INTEGER NOT NULL REFERENCES posting(id) ON DELETE CASCADE,
  trigger TEXT NOT NULL,            -- new | backlog | reader
  -- requested | running | ok | unreadable | cut_off | input_cut | timeout |
  -- interrupted | unreachable | refused | busy | misconfigured
  -- | cancelled  -- a queued attempt the reader cleared before it started
  --                (`vedetta ai-review --unqueue`): terminal, costs the posting no
  --                attempt, and the reason there is still no DELETE on this table.
  outcome TEXT NOT NULL,
  requested_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
  error TEXT,
  dialect TEXT, endpoint_host TEXT, hosted INTEGER, model TEXT, model_reported TEXT,
  prompt_version INTEGER, request_hash TEXT,
  input_hash TEXT REFERENCES ai_input(hash),  -- the block AS SENT
  uncut_hash TEXT,                  -- title + location + full stored text, for staleness
  input_basis TEXT,                 -- full-text | title-fallback | title-only
  text_origin TEXT, text_chars INTEGER, sent_chars INTEGER,
  asked TEXT,                       -- JSON snapshot: brief, criteria, weights, threshold
  asked_hash TEXT,                  -- of what is SENT: brief, ids, questions
  marks TEXT,                       -- JSON: id -> mark, quote, verified, why
  reply TEXT,                       -- the model's own words, capped
  prompt_tokens INTEGER, output_tokens INTEGER, duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS ai_review_posting ON ai_review(posting_id, id);

-- Small named values: the baseline, the lease, the backoff, and the worker's last cycle and last error.
CREATE TABLE IF NOT EXISTS ai_state (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, at TEXT NOT NULL);

-- The advert block as sent, content-addressed: one row per distinct block and NOT
-- one per attempt. It exists because `reread-text` overwrites posting_text in place
-- (vedetta/reread.py:519-522), after which an old review's quotations could not be
-- rechecked and guarantee G6 would rest on a stored flag instead of on evidence.
CREATE TABLE IF NOT EXISTS ai_input (
  hash TEXT PRIMARY KEY, text TEXT NOT NULL, stored_at TEXT NOT NULL);

-- A finished attempt is never rewritten, enforced here rather than promised in a
-- docstring: the only row an UPDATE may touch is one still requested or running.
CREATE TRIGGER IF NOT EXISTS ai_review_never_rewritten
BEFORE UPDATE ON ai_review
WHEN old.outcome NOT IN ('requested', 'running')
BEGIN
  SELECT RAISE(ABORT, 'a finished ai_review row is never rewritten');
END;

-- And never replaced, which is a second statement and not the same one. SQLite
-- implements REPLACE as delete-then-insert, so `INSERT OR REPLACE INTO ai_review`
-- naming a row that exists fires no UPDATE trigger at all and would overwrite a
-- finished attempt with a forged one. A BEFORE INSERT trigger runs before the
-- conflict is resolved, so this one refuses first. `new.id` is NULL for an insert
-- that does not name one - every insert this program makes - so the ordinary path
-- is untouched; an INSERT naming an id that already exists is refused whatever its
-- conflict clause, OR IGNORE included.
CREATE TRIGGER IF NOT EXISTS ai_review_never_replaced
BEFORE INSERT ON ai_review
WHEN EXISTS (SELECT 1 FROM ai_review WHERE id = new.id)
BEGIN
  SELECT RAISE(ABORT, 'an ai_review row is never replaced');
END;

-- There is deliberately no BEFORE DELETE trigger here. Deleting an ai_review row is
-- refused by the authorizer in review/store.py, on every row and not only a
-- finished one, because nothing in the review deletes one. A trigger would also
-- fire on the ON DELETE CASCADE from posting, through the run's own connection,
-- and so would stop the run deleting a posting - which is not the review's business
-- to prevent. A later change that genuinely needs to delete an attempt must reopen
-- that decision in the authorizer, deliberately.
-- Clearing a queue of `requested` rows did reopen it - the one caller with a real
-- reason - and left it closed: it writes the `cancelled` outcome instead, so the
-- record keeps what the reader asked for and then withdrew. The four reasons are in
-- the docstring of vedetta/review/store.py.
"""


# Additive migrations only: {table: {column: definition}}. CREATE TABLE IF NOT EXISTS
# does nothing to a table that already exists, so a new column needs this. Additive
# is the only kind allowed here - a destructive migration on a database holding the
# operator's triage decisions is not something a start-up path should be able to do.
MIGRATIONS = {
    "run": {
        "state": "TEXT NOT NULL DEFAULT 'finished'",
        "heartbeat_at": "TEXT",
        "error": "TEXT",
    },
    "source": {
        "params": "TEXT",
    },
    "source_poll": {
        "note": "TEXT",
    },
    "posting": {
        "workable": "INTEGER NOT NULL DEFAULT 1",
        "blocked_by": "TEXT",
        "is_remote": "INTEGER NOT NULL DEFAULT 0",
        "is_hybrid": "INTEGER NOT NULL DEFAULT 0",
    },
}


def _migrate(conn: sqlite3.Connection) -> list[str]:
    applied = []
    for table, columns in MIGRATIONS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not existing:
            continue
        for column, definition in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                applied.append(f"{table}.{column}")
    if applied:
        conn.commit()
    return applied


def source_dict(row) -> dict:
    """A `source` row as the adapter reads it: columns, plus `params` spread out.

    The one place the JSON is read back. Every reader of `SELECT s.*` that hands the
    result to an adapter or a page goes through here, so they all see the same thing.
    A stored parameter that collides with another key of the row is refused loudly:
    one of the two values would otherwise be dropped without a word.
    """
    source = dict(row)
    raw = source.pop("params", None)
    if raw:
        extra = json.loads(raw)
        clash = sorted(set(extra) & set(source))
        if clash:
            raise ValueError(
                f"source {source.get('id')}: stored params {clash} collide with "
                f"other fields of the row")
        source.update(extra)
    return source


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    # Migrate before the schema script, because the script creates indexes that
    # reference the new columns.
    _migrate(conn)
    conn.executescript(SCHEMA)
    return conn


def ro_uri(path: str | Path) -> str:
    """The SQLite URI that opens exactly `path`, read-only, whatever its characters.

    `f"file:{path}?mode=ro"` does not: a `?` in the path ends it and turns the rest into
    parameters, a `#` starts a fragment, and `%` sequences are decoded. Measured on
    2026-12-15, a path with a `?` opened - and created and wrote - another file,
    read-write. `as_uri` percent-encodes the path; it needs one that is absolute, and
    `absolute()` makes it so without touching `..`: `os.path.abspath` would fold
    `link/..` by its text, and reach another file where `link` is a symbolic link.
    """
    return Path(path).absolute().as_uri() + "?mode=ro"


def check(path: str | Path) -> dict:
    """Read-only integrity check.

    Opened read-only on purpose: a plain connect() against a missing file creates
    an empty database and then every check passes against nothing.
    """
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return {"ok": False, "reason": "missing or empty"}
    conn = sqlite3.connect(ro_uri(p), uri=True)
    try:
        objects = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
        return {"ok": objects > 0 and quick == "ok", "objects": objects, "quick_check": quick}
    finally:
        conn.close()
