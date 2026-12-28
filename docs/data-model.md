# Data model — step E

> **This is the design, not the schema.** It was written before any code, and the
> schema that shipped is `vedetta/db.py` — commented, migrated additively, and the
> only authority. Read this file for *why* the shape is what it is; read `db.py` for
> what the database actually contains.
>
> What diverged, as of 2026-10-09: eleven tables were designed and **sixteen** exist.
> `source_candidate` was never built — discovery proposes into the watchlist file
> instead, where a human confirms it, which ADR-0012 and the enrolment rule explain.
> Five tables arrived later and are documented in `db.py`: `posting_place` and
> `posting_skill` (a free-text column cannot be faceted), `place_meta` (which place is
> inside which, derived from the data), `run_event` (so a running poll can say where
> it has got to) and `triage_event` (append-only, so clearing a decision does not
> erase that it was made). A `mail_observation` table also exists in the author's own
> database as an orphan: the mailbox feature was built, removed at the operator's
> request, and the table it had created was left behind rather than dropped. It is not
> in the shipped schema.
>
> Step 0.5 confirmed that against the live database: production holds **36** objects
> against the **33** of the schema as shipped then (the repository at `ae75d5e`), and the
> three are that orphan table, its index and its autoindex. The repository keeps both
> schemas frozen as test fixtures (`tests/fixtures/schema_ae75d5e.sql`,
> `tests/fixtures/schema_prod_20261112.sql`, the second "read from sqlite_master on
> 2026-11-12": `tests/test_migrate_existing_db.py:20-25`). I loaded each into an in-memory
> SQLite: 33 and 36 objects, the extra three named `mail_observation`,
> `mail_observation_open` and `sqlite_autoindex_mail_observation_1`. The live read itself is
> step 0.5's and is not repeated here. Since P4 the shipped schema has 34 objects (16 tables
> and 18 indexes, counted the same way), the new one being `posting_text`.
>
> **And since ADR-0018 it has 42: 19 tables, 21 indexes and the first 2 triggers this
> schema has ever had.** Counted the same way, by loading `db.SCHEMA` into an in-memory
> SQLite and reading `sqlite_master` (2026-12-21). The eight new objects are the three
> tables of the optional AI review, described in their own section below, the index
> `ai_review_posting`, the two autoindexes SQLite makes for the two `TEXT PRIMARY KEY`
> columns, and the two triggers that refuse a rewrite or a replacement of a finished
> attempt. The sentence above is left as it was written: it was true of P4, and a record
> that is rewritten each time it goes stale is no record.
>
> **And since 2026-12-23, deployed 2026-12-24, 44: 19 tables, 23 indexes and 2
> triggers**, counted the same way. The two new objects are the indexes
> `posting_first_seen` on `posting(first_seen_run)` and `sighting_posting` on
> `sighting(posting_id)` (backlog D47 and D48). The production database, read-only on
> 2026-12-24, counted 45 objects after the deployment and 47 once the first writing open
> had built the two: three more than the shipped schema, before and after.
>
> The event storming below needed no revision, which is the part worth noticing: the
> sixteen domain events in time order survived implementation unchanged.

**Date:** 2026-10-07
**Phase:** Step E of the design method (ADR-0004), reached with the real field shapes
of nine hiring platforms in hand rather than with assumptions.
**Shaped primarily by:** ADR-0012 (redundancy) and ADR-0013 (generic and publishable).

## Event storming — the domain in time order

Written as events because the entities fall out of them, and because the events are
what the digest and the health report are made of.

**Setting up a watch**

1. An employer is added to the watchlist.
2. Discovery runs for that employer. *Every* technique runs and each produces
   candidate sources carrying its evidence.
3. A human reviews the candidates with sample postings visible, and **confirms** one
   or more — or **rejects** them, with the reason recorded so the same wrong candidate
   is not proposed again.
4. A source is enrolled, stamped with who verified it and when.

**The daily loop**

5. A run starts.
6. Each enabled source is polled. It **succeeds**, **errors**, or **returns nothing** —
   three outcomes, never two.
7. Each item returned is a **sighting**.
8. A sighting is reconciled against known postings: a new posting, or another sighting
   of one already known, possibly through a different route.
9. A posting stops being sighted by a source that is otherwise healthy → candidate for
   **closed**.
10. Labellers run over new postings. Each attaches labels with its own provenance.
11. Postings are checked against the imported application history → **already applied**.
12. A source that has returned nothing for several runs while sibling sources for the
    same employer still work → **suspected fault**.
13. The digest is composed: ranked postings, then everything else, then the health
    section.
14. The run finishes and is recorded whether or not anything was sent.

**Afterwards**

15. The operator triages a posting: interested, dismissed, applied.
16. A posting reappears under a new identifier after having closed → **repost**
    (recorded; not acted on in the first release).

Three things in that list exist only because of ADR-0012 — events 6, 12 and the health
section of 13 — and they are the entire difference between a notifier that can be
trusted and one that goes quiet.

## Entities

```
employer ──1:N── source ──1:N── sighting ──N:1── posting ──1:N── label
    │                │                               │
    │                └──1:N── source_poll            ├──1:1── triage
    │                              │                 └──N:M── tracker_match
    └──1:N── source_candidate      └──N:1── run
```

The shape worth noticing: **an employer has many sources, and a posting has many
sightings.** Both plural facts are the redundancy of ADR-0012 expressed as structure
rather than as intention.

## Schema

SQLite, WAL mode. Written as the intent, not as final DDL.

```sql
-- WHO we watch. Configuration-derived, not authored in the database.
CREATE TABLE employer (
  id            INTEGER PRIMARY KEY,
  key           TEXT NOT NULL UNIQUE,      -- stable slug from configuration
  display_name  TEXT NOT NULL,
  channel       TEXT NOT NULL,             -- free-form; the user defines the taxonomy
  homepage      TEXT,
  careers_url   TEXT,
  enabled       INTEGER NOT NULL DEFAULT 1,
  notes         TEXT
);

-- HOW we reach them. Many per employer, on purpose.
CREATE TABLE source (
  id             INTEGER PRIMARY KEY,
  employer_id    INTEGER NOT NULL REFERENCES employer(id),
  platform       TEXT NOT NULL,            -- greenhouse | workday | eightfold | ...
  identifier     TEXT NOT NULL,            -- slug/tenant, EXTRACTED, never guessed
  endpoint       TEXT,                     -- resolved URL when not derivable
  discovered_by  TEXT NOT NULL,            -- which technique proposed it
  evidence       TEXT,                     -- JSON: what justified it
  -- For platform='sitemap': the pattern that separates job pages from content pages.
  -- This MUST be per-source. A single global pattern was proven wrong in both
  -- directions within one hour (LOG-20261007-07): too loose matched
  -- 'careers-blog', too strict lost an employer whose jobs live at /careers/<uuid>.
  job_url_pattern TEXT,
  job_url_exclude TEXT,
  verified_on    TEXT,                     -- NULL = never human-confirmed = never polled
  verified_note  TEXT,                     -- e.g. the sample titles that were checked
  enabled        INTEGER NOT NULL DEFAULT 1,
  health         TEXT NOT NULL DEFAULT 'unknown',  -- ok | empty | error | suspect
  UNIQUE (employer_id, platform, identifier)
);

-- Candidates that were proposed and NOT accepted. Kept so they are not re-proposed.
CREATE TABLE source_candidate (
  id            INTEGER PRIMARY KEY,
  employer_id   INTEGER NOT NULL REFERENCES employer(id),
  platform      TEXT, identifier TEXT, endpoint TEXT,
  discovered_by TEXT NOT NULL,
  evidence      TEXT,
  sample        TEXT,                      -- the titles a human actually saw
  outcome       TEXT NOT NULL,             -- pending | confirmed | rejected
  reason        TEXT,                      -- WHY rejected — 'returned an asphalt contractor'
  seen_at       TEXT NOT NULL
);

CREATE TABLE run (
  id          INTEGER PRIMARY KEY,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  trigger     TEXT NOT NULL,               -- schedule | manual | backfill
  seeding     INTEGER NOT NULL DEFAULT 0,  -- 1 = every source was seeding when the run
                                           -- started; whether the digest is sent is
                                           -- decided after the polls
  digest_sent INTEGER NOT NULL DEFAULT 0
);

-- One row per source per run. ALWAYS written, including on failure.
CREATE TABLE source_poll (
  id          INTEGER PRIMARY KEY,
  run_id      INTEGER NOT NULL REFERENCES run(id),
  source_id   INTEGER NOT NULL REFERENCES source(id),
  outcome     TEXT NOT NULL,               -- ok | empty | error
  http_status INTEGER,
  item_count  INTEGER,
  duration_ms INTEGER,
  error       TEXT,
  UNIQUE (run_id, source_id)
);

-- The canonical posting, independent of how many routes saw it.
CREATE TABLE posting (
  id             INTEGER PRIMARY KEY,
  employer_id    INTEGER NOT NULL REFERENCES employer(id),
  title          TEXT NOT NULL,
  title_norm     TEXT NOT NULL,            -- for reconciliation
  location       TEXT,
  location_norm  TEXT,
  url            TEXT,
  published_at   TEXT,                     -- from the platform when supplied
  first_seen_run INTEGER NOT NULL REFERENCES run(id),
  last_seen_run  INTEGER NOT NULL REFERENCES run(id),
  closed_run     INTEGER REFERENCES run(id),
  is_pipeline    INTEGER,                  -- talent pool rather than an opening
  dup_of         INTEGER REFERENCES posting(id),  -- suspected duplicate, NOT merged
  raw            TEXT                      -- the payload as the adapter chose to keep it
);

-- Every time a route saw a posting. The audit trail for redundancy.
CREATE TABLE sighting (
  id           INTEGER PRIMARY KEY,
  run_id       INTEGER NOT NULL REFERENCES run(id),
  source_id    INTEGER NOT NULL REFERENCES source(id),
  posting_id   INTEGER NOT NULL REFERENCES posting(id),
  platform_key TEXT NOT NULL,              -- the platform's own id: the strong key
  content_hash TEXT NOT NULL,              -- detects edits
  UNIQUE (run_id, source_id, platform_key)
);

-- Labels accumulate. They never collapse into one opaque score.
CREATE TABLE label (
  id          INTEGER PRIMARY KEY,
  posting_id  INTEGER NOT NULL REFERENCES posting(id),
  rule_id     TEXT NOT NULL,               -- from the rule file; not a code constant
  kind        TEXT NOT NULL,               -- gate | cluster | geography | pipeline | note
  severity    TEXT NOT NULL,               -- blocking | warning | info | positive
  value       TEXT,                        -- the extracted value, e.g. "5"
  explain     TEXT NOT NULL,               -- human-readable, from the rule
  produced_by TEXT NOT NULL,              -- rules | platform_field | ai_worker
  confidence  REAL,
  created_at  TEXT NOT NULL
);

CREATE TABLE triage (
  posting_id INTEGER PRIMARY KEY REFERENCES posting(id),
  state      TEXT NOT NULL,                -- interested | dismissed | applied
  note       TEXT,
  decided_at TEXT NOT NULL
);

-- Imported read-only from the user's own tracker files. Never written back.
CREATE TABLE tracker_entry (
  id            INTEGER PRIMARY KEY,
  source_file   TEXT NOT NULL,
  employer_name TEXT NOT NULL,
  role          TEXT,
  status        TEXT,
  applied_on    TEXT,
  imported_at   TEXT NOT NULL
);

CREATE TABLE tracker_match (
  posting_id       INTEGER NOT NULL REFERENCES posting(id),
  tracker_entry_id INTEGER NOT NULL REFERENCES tracker_entry(id),
  confidence       REAL NOT NULL,
  PRIMARY KEY (posting_id, tracker_entry_id)
);
```

### Four decisions embedded in that schema

**`verified_on IS NULL` means never polled.** The human-confirmation rule from the
discovery work is enforced by the schema, not by remembering it. A source that no one
has looked at cannot contribute postings.

**`source_poll` is always written.** Including on error, including on empty. This is
the row that makes silence impossible — the digest's health section is a query over
this table, and an absent row is itself a detectable fault.

**`dup_of` points at a suspicion, it does not merge.** When reconciliation is unsure
whether two sightings are the same job, both postings survive and one is flagged.
Showing a duplicate costs a glance; merging wrongly hides a posting, and hiding is the
failure this project exists to prevent.

**`rule_id` is a string from a file.** Not an enum in code. That is ADR-0013 made
structural: adding a gate is editing a data file.

### Two additions after the design (Phase 2)

The SQL above is the step-E intent and is left as it was; `vedetta/db.py` is the
authority. Two things arrived in Phase 2 that it does not show.

**`source.params`**, a nullable `TEXT` column holding a JSON object: the source keys the
platform's adapter declares in `Adapter.params` that have no column of their own
(`vedetta/db.py:46-49`; added to existing databases by `MIGRATIONS`, `db.py:351-353`).
`sync_watchlist` writes it, `NULL` when there are none (`vedetta/config.py:162-163`,
`:186`), and `source_dict` spreads it back into the dict `fetch` receives, refusing a stored
key that collides with another field of the row (`db.py:381-399`). `job_url_pattern` and
`job_url_exclude` stay columns of their own (`config.py:124-126`).

**`posting_text`**, one row per posting: `posting_id` (primary key, references `posting`,
`ON DELETE CASCADE`), `text`, `origin`, `stored_at` (`db.py:141-152`). It holds the text
the rule engine read when the posting was first seen, kept whole so that `relabel` judges
the same words again. `origin` is `first-sight`, `title-fallback` (the adapter gave no
text, so the title was read as the body), `backfill-greenhouse`, or `late-read` - the
advert was read by `reread-text` after the posting had been stored with its listing row
as its whole text (`db.py:146`; `vedetta/run.py:666-672`; `vedetta/backfill.py:29`;
`vedetta/reread.py:144`). It is its own table, not a
column of `posting`, and **a missing row means "never stored"**, which `relabel` treats
differently from a stored title: for a posting with no row, what cannot be recomputed is
not deleted (`db.py:141-145`; `run.py:890-898`). A row stored by first sight is never
overwritten by `backfill-text` (`backfill.py:93-97`).

`reread-text` is the one command that overwrites a stored text, and it overwrites only a
row whose text equals the adapter's own join of its listing parts - a posting whose advert
was asked for and not obtained. Its `UPDATE` carries the old text as a guard, so the write
is a no-op if anything changed the row since it was read. It writes no `sighting`, and it
writes neither `posting.location` nor `posting.location_norm`: those belong to
`label_posting` and to reconcile rule 2, and a text rewrite is no licence to move them
(`vedetta/reread.py`).

### Later additions to the schema

The SQL above is not amended; `vedetta/db.py` is. What it holds that the SQL does not,
as of 2026-12-08 (commit `c3482da`). Some arrived by `MIGRATIONS`
(`db.py:345-363`), some in `CREATE TABLE`:

- **`source_poll.outcome` has four values, not three: `ok`, `empty`, `partial`, `error`.**
  `partial` means the platform answered and the postings are usable, but the listing was
  demonstrably incomplete (a board that changed while it was paginated, records without
  a key, adverts left unread past the detail budget - backlog D27 -, a Workday board
  past this adapter's own page cap, or - by the runner's guard - a poll whose keys
  all changed), and it is decided before `empty`, so a poll with no items that the
  adapter calls incomplete is `partial`, not `empty`; it is recorded with a note and blocks closure for that employer
  (`vedetta/run.py:292-307`). `source.health` takes the same four words after a poll, and
  `unknown` before one; `suspect` is never written.
- **`source_poll.note`**: something survivable worth saying, kept apart from `error`,
  which stays reserved for why a poll failed.
- **`run.state`** (`running`, `finished` or `failed`), **`run.heartbeat_at`** and
  **`run.error`**: a run started from the interface works in a background thread, and a
  `running` row with a cold heartbeat means the process died.
- **`posting.workable`**, **`blocked_by`**, **`is_remote`**, **`is_hybrid`**: the
  reader's profile folds a posting out of the default view; nothing is deleted.
- **`label`** has `UNIQUE (posting_id, rule_id, produced_by)`. Indexes the SQL does not
  show: `posting_recon (employer_id, title_norm, location_norm)`, `posting_workable
  (workable, closed_run, id)` and `sighting_key (source_id, platform_key)`, and one on
  each later table (`run_event_run`, `posting_place_place`, `place_meta_parent`,
  `place_meta_canon`, `posting_skill_term`, `triage_event_posting`); since 2026-12-23,
  deployed 2026-12-24, also `posting_first_seen (first_seen_run)` and
  `sighting_posting (posting_id)`. Every foreign key
  cascades on delete except the four on `posting` that point at a run or at another
  posting: `first_seen_run`, `last_seen_run`, `closed_run` and `dup_of`. Three columns
  have defaults: `employer.channel` (`'default'`), `source.discovered_by` (`'config'`),
  `run.trigger` (`'manual'`).

Tables that exist and are not above: `run_event`, `posting_text`, `posting_place`,
`posting_skill`, `place_meta`, `triage_event` (sixteen in all, the header counts them).

### Three tables after the design (the optional AI review, ADR-0018)

Additive, and `vedetta/db.py` is still the authority — these are described here because
a reader of this file would otherwise meet three tables it never mentions, which bring
the count to nineteen. They are written **only** through `vedetta/review/store.py`, whose
connection installs a SQLite authorizer that refuses an INSERT, UPDATE or DELETE on every
other table, every DDL statement, `ATTACH`, and every PRAGMA that assigns. So a wrong
UPDATE in the review, or in anything holding that connection, raises instead of reaching
`posting` or `triage`: the reader's triage decisions cannot be rewritten by a bug in a
feature that is meant to be optional.

None of the three appears in `MIGRATIONS`, and that is not an oversight.
`CREATE TABLE IF NOT EXISTS` creates a table on a database that already exists as
readily as on an empty one; `MIGRATIONS` exists for a new **column** on a table that is
already there, which `IF NOT EXISTS` would silently skip. The three tables are created
on every installation, whether or not the review is ever switched on, so `objects` in
`/health` and in `vedetta api v1 check` counts them (42 on a fresh database); they stay
empty while the review is off.

**`ai_review`** — one row per attempt, **failures included**, because an attempt with no
row would be silence. `outcome` is `requested` or `running` while it is open, and then
one of `ok`, `unreadable`, `cut_off`, `input_cut`, `timeout`, `interrupted`,
`unreachable`, `refused`, `busy`, `misconfigured` or `cancelled`. The split between
those last groups is the whole retry policy: a failure *of the posting* counts towards
the three that retire it (ADR-0018, A2), a failure *of the endpoint* counts for nothing —
a model that could not be reached has said nothing about the advert — and `cancelled`
counts as neither, because nothing was sent. `trigger` is `new`, `backlog` or `reader`;
a person's "Try again" on a retired posting opens a `reader` row (A8). The row also
keeps what was asked (`asked`, a JSON snapshot of the brief, criteria, weights and
threshold) and what came back (`marks`, `reply`, the token counts, `model_reported` as
the **server** named it, not as the configuration did).

**`ai_state`** — key, value, timestamp. Six keys live in it: the baseline run id that
stops switching the feature on from reviewing the whole history (`baseline`), the
one-call-at-a-time lease (`lease`), the endpoint's backoff (`backoff`), and the
worker's last cycle and last error with its time (`worker-cycle`, `worker-error`,
`worker-error-at`).

**`ai_input`** — the advert block **as sent**, content-addressed: `hash` is the primary
key, so there is **one row per distinct block and not one per attempt**; three attempts
on the same advert share one row. It is **never pruned**: nothing in the review deletes
from it, and it is what makes a stored review's quotations checkable a year later. The
review's authorizer does allow a DELETE there; what protects a block some attempt points
at is the foreign key from `ai_review.input_hash`, so on any connection opened by
`db.connect`, which sets `PRAGMA foreign_keys=ON`, that block cannot be deleted - not by
a mistake, and not by a future pruning job that has not thought about it. A block no
attempt references can be.

It exists because `reread-text` overwrites `posting_text` in place. Without it, the words
a model was shown are gone as soon as that command runs, and a quotation could no longer
be rechecked: guarantee G6 would rest on a flag stored at the time rather than on
evidence anyone can re-derive.

**Two hashes of one advert, and which decides what.** Substituting one for the other is
the defect the docstring of `review/store.py` exists to prevent, so it is written here
too:

- **`uncut_hash`** — of the title, the location and the **whole stored text** — decides
  **eligibility, staleness and coverage**. It does not move when
  `limits.max_advert_chars` moves, which is the entire point: changing how much of an
  advert is sent must re-review **nothing** automatically.
- **`input_hash`** — of the block **as sent**, cut to that limit — decides **quote
  verification** only, because a quotation is evidence against the bytes the model saw
  and against nothing else. It is the key of `ai_input`.

Compare `input_hash` where `uncut_hash` is meant and every advert longer than either
limit becomes an automatic candidate for ever, re-reviewed on every cycle because of a
configuration edit nobody connected to it.

**Two triggers, which are the first in this schema.** They state one rule each, and they
are two statements rather than one because a different mechanism defeats each:

- `ai_review_never_rewritten`, BEFORE UPDATE: the only row an UPDATE may touch is one
  still `requested` or `running`. In the trigger and not in a WHERE clause, so a
  hand-written UPDATE through any connection is refused too.
- `ai_review_never_replaced`, BEFORE INSERT: SQLite implements REPLACE as
  delete-then-insert, so `INSERT OR REPLACE` naming an existing row fires **no** UPDATE
  trigger at all and would overwrite a finished attempt with a forged one. A BEFORE
  INSERT trigger runs before the conflict is resolved, so this one refuses first.

There is deliberately **no** BEFORE DELETE trigger. Deleting an `ai_review` row is
refused by the authorizer instead, on every row and not only a finished one, because a
trigger would also fire on the `ON DELETE CASCADE` from `posting` — and so would stop the
run deleting a posting, which is not the review's business to prevent. Clearing a queue
writes the `cancelled` outcome rather than deleting the rows, so the record keeps what
the reader asked for and then withdrew.

### Two tables after the design (the no-route rule, ADR-0022)

Additive, and `vedetta/db.py` is still the authority (`db.py:141-165`). Written only by
`vedetta/noroute.py`, on the run's connection: the restore step and the end step each
commit once, at their end. Created by `CREATE TABLE IF NOT
EXISTS` on every installation, so neither appears in `MIGRATIONS`. `no_route_event` cascades on
delete from `run`, `posting` and `employer`; `no_route_notice` (which has no posting
reference) from `run` and `employer`. The code was built on 2026-12-25; it is not
deployed and has not run on the production database, so no production database holds
these tables yet.

**`no_route_event`** - one row for every change the rule makes to `posting.closed_run`,
in either direction, appended and never rewritten. Columns: `id`, `run_id` (the run that
made the change), `posting_id`, `employer_id`, `kind` (`ended` or `restored`), `why`,
`anchor_run` and `run_days`. `why` is "no enabled and verified source" for an `ended` row
(the only cause the code writes), and "route back" or "rule switched off" for a
`restored` row. `anchor_run` (where the wait started: the run of the employer's
last poll, or, if none of its sources was ever polled, the last run that saw one of its
postings) and `run_days` (the run days counted) are set on `ended` rows only. Two indexes:
`no_route_event_posting (posting_id, run_id)` and `no_route_event_run (run_id)`. A posting
counts as ended by this rule only while an `ended` row exists whose `run_id` equals the
posting's current `closed_run` (`noroute.ended_clause`): a later closure by the ordinary
rule, or a reopening, makes that false without any write to this table.

**`no_route_notice`** - one row for each employer a scheduled run listed as waiting to be
ended (the digest's TO BE ENDED block), written by the end step. Primary key `(run_id,
employer_id)`; `anchor_run` is the anchor when the notice was written and `open_count` the
employer's open postings at that moment. The wait is the number of distinct UTC dates
among an employer's notices written by finished scheduled runs after its anchor; two
scheduled runs on one date count once, and an employer comes due at 28 (`WAIT_DAYS`,
`noroute.py`).

### One table after the design (the kept digest text)

Additive, and `vedetta/db.py` is still the authority. Created by `CREATE TABLE IF NOT
EXISTS` on every `db.connect`, so it does not appear in `MIGRATIONS`; it cascades on delete
from `run`. Its SQL is in one place, `vedetta/digest/dispatch.py`, which `dispatch`,
`vedetta outbox --sent`, `vedetta digest --as-sent` and the run page all use. The code was
built on 2026-12-28; it is not deployed, so no production database holds the table yet.

**`digest_text`** - one row for every digest text `dispatch` composed, appended after the
delivery step. Columns: `id`, `run_id`, `composed_at` (UTC ISO stamp), `action`
(`skipped`, `queued`, `sent` or `unsendable`, the outcome of `dispatch`), `rebuilt` (1 for
a digest rebuilt by `vedetta digest --run N`), `subject` and `body` (byte for byte as
composed) and `sent_at` (UTC ISO stamp of the recorded delivery, NULL until then). One
index, `digest_text_run (run_id, id)`. `sent_at` is the only column ever updated: after
an SMTP send once `run.digest_sent` is set, or by `vedetta outbox --sent N` on the latest
`queued` or `unsendable` row of run N. A run can hold several rows: a rebuilt digest adds
one beside the live one.

## Reconciliation

In strength order. Weaker rules never override stronger ones.

1. **Same source, same `platform_key`** → the same posting. Exact, and the normal case.
2. **Different sources, same employer, identical normalised title and location** →
   the same posting. Normalisation is conservative: case, whitespace, punctuation, and
   bracketed suffixes like `(m/f/d)` or `(x/f/m)`, which the census showed are common.
3. **Different sources, same employer, similar title** → two postings, one marked
   `dup_of`. Flagged for a human, never merged automatically.
4. **A posting absent from a source whose poll outcome was `ok`** → candidate for
   closed, but only after it is also absent from every *other* healthy source for that
   employer. A posting missing from one route while another still sees it is a **source
   fault**, not a closure. This is precisely the single-point-of-failure case ADR-0012
   exists to catch.

   As built (`vedetta/run.py`, `close_missing`): an employer's postings are closed only
   when none of its sources polled `error` or `partial` in that run and at least one
   polled `ok`. A `partial` listing came back short, or left adverts unread past the
   detail budget, so a posting absent from it may still be open.

5. **An employer enabled but with no enabled, verified source, listed on 28 distinct run
   days** → its open postings are ended (`vedetta/noroute.py`, ADR-0022). Triggered only
   by the end step of a scheduled run, never by a manual or web run, never with
   `no_route.enabled: false`, never in a run whose digest is not mailed (fully seeded,
   nothing new: the next scheduled run that mails its digest ends them, within the limit
   below), and
   only when the open postings of all due employers together are at most 750 (`LIMIT`);
   above that nothing is ended and the digest says so (HELD). It writes one `ended` row
   in `no_route_event` per posting and sets `posting.closed_run` to that run; it also
   writes the run's `no_route_notice` rows. It never deletes a posting, a sighting or a
   triage decision, and it is not a closure by the employer: the figure is kept out of
   the digest's CLOSED SINCE LAST RUN and shown as "Ended: no route". It is undone by the
   restore step at the start of every later run: when the employer is back in the polling
   selection (an enabled, verified source again), or, with `no_route.enabled: false`, for
   every employer, the step writes one `restored` row per posting and clears `closed_run`
   (`first_seen_run` and `last_seen_run` are kept). Rule 4 then closes again what the
   returned source no longer lists.

## Configuration

Three files. The repository ships `.example` versions of each and no real data.

**`watchlist.yaml`** — who, where, and the evidence trail:

```yaml
employers:
  - key: example-corp
    display_name: Example Corp
    channel: private            # the user defines their own channels
    careers_url: https://example.com/careers
    sources:
      - platform: greenhouse
        identifier: examplecorp
        verified_on: 2026-10-07
        verified_note: "checked 3 titles, all plausible for this employer"
      - platform: workday       # a second route, deliberately
        identifier: examplecorp/External
        verified_on: 2026-10-07
```

**`rules.yaml`** — the part that must not become code. The `unless` clause is the heart
of it: it is what separates a blocking language requirement from a desirable one, which
is the distinction the operator's own notes identify as decisive.

```yaml
profile:
  languages: [it, en]
  work_authorisation: [eu]
  max_years_experience: 2

rules:
  - id: language-gate
    kind: gate
    severity: blocking
    explain: "Requires a language outside the profile"
    when:
      - matches: '(?i)\b(fluent|fluency|native|proficient|required)\b.{0,40}\b(french|german|spanish|dutch|portuguese)\b'
      - matches: '(?i)\b(french|german|spanish|dutch|portuguese)\b.{0,30}\b(required|mandatory|essential|compulsory)\b'
    unless:
      - matches: '(?i)\b(french|german|spanish|dutch|portuguese)\b.{0,40}\b(asset|a plus|advantage|nice to have|desirable|beneficial)\b'

  - id: seniority-threshold
    kind: gate
    severity: warning
    explain: "Asks for more years than the profile has"
    extract: '(?i)(\d{1,2})\s*\+?\s*years?\b'
    compare: { operator: gt, field: max_years_experience }

  - id: talent-pipeline
    kind: pipeline
    severity: info
    explain: "A continuous pipeline, not a current opening"
    when:
      - matches: '(?i)(talent (pool|community|pipeline)|no open requirement|spontaneous application)'

  - id: cluster-cloud-devops
    kind: cluster
    severity: positive
    explain: "Cloud / DevOps / SRE cluster"
    when:
      - matches: '(?i)\b(cloud|devops|sre|site reliability|platform) engineer\b'
```

**`settings.yaml`** — digest hour and timezone, mail destination, which discovery
techniques are enabled, the optional AI worker's address (absent by default), tracker
file paths and reader type, and the ranking weights.

### Two notes on the configuration

**Timezone is explicit, not inherited.** The server runs in UTC, so a fixed cron hour
drifts by an hour across the European daylight-saving change — which is three weeks
away. The digest hour is stored with its zone and resolved at run time.

**Ranking weights are configuration, not a model.** A posting's position is a
transparent sum over its labels, so it can be explained in one line in the digest and
disagreed with. Per ADR-0006 and H-3 in the hardware register, an embedding distance
would be a judgement wearing a numeric disguise; a weighted label sum is arithmetic
over facts a human can see.

## What step D should build first

The walking skeleton, in the order that surfaces risk earliest:

0. Two adapter kinds, because they cover different halves of the population:
   **Greenhouse** (22 employers, a JSON API) and **sitemap + structured data**
   (platform-independent, 6 employers confirmed and the most likely path for the rest).
1. Start with Greenhouse alone for the skeleton; add the sitemap adapter immediately
   after, since it is what makes coverage grow without per-platform work.
2. `run` → `source_poll` → `sighting` → `posting`, with a silent seeding run.
3. Three rules from a file, producing labels.
4. A digest email with a health section, sent to a real mailbox.
5. Deployed as a container on the server, bound to loopback, with a daily schedule.

One employer, one platform, three rules, one email. Everything after that is breadth
on a skeleton that has already been proven to stand up.
