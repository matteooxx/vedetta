# ADR-0022 — Postings of an employer with no route left to poll are ended by the daily run, after a wait, reported, and restored when a route comes back

**Date:** 2026-12-24
**Status:** Accepted by the operator on 2026-12-24 (the acceptance line at the end of this
record). Built on 2026-12-25, not deployed.
File and line citations in this record are to commit 528e92e, the code as it stood when
the record was written.

## Context

An employer's open postings are closed only by a poll of one of its sources:
`close_missing` closes what a complete poll no longer lists (`vedetta/run.py:549`). An
employer that is still enabled but has no enabled, verified source left is polled by
nobody, so its open postings stay open for ever. The digest already names such an
employer in NOT WATCHED (`run.unwatched`, predicate at `vedetta/run.py:104-108`), but its
postings go on counting as open in the dashboard, in insights and in the API. This is the
general shape of the hole recorded under D15 (`docs/improvements-backlog.md:963`), where
152 postings of one employer stayed open after its route was switched off.

A read-only measurement on production on 2026-12-24, after run 105, found a cohort of
open postings held by a few employers in this shape.

ADR-0012 sets the default for two routes that disagree: "showing too much is the safe
direction" (`docs/decisions/ADR-0012-redundant-by-design.md:99-101`). That default
assumes that evidence will come one day and correct it. For an employer with no route, no
evidence will ever come, so the default can never be corrected.

## Decision

### The rule

1. A scheduled run ends the open postings of an employer that is enabled but has no
   enabled, verified source. "Ended" means `closed_run` is set to that run.
2. An employer comes due only after 28 distinct UTC dates of finished scheduled runs that
   warned about it in the digest. The count starts at the employer's last poll, and never
   before the first run on the new code.
3. Each ending and each undo is one appended row in a new table, `no_route_event`. Each
   daily warning is one row in a new table, `no_route_notice`.
4. A run never ends more than 750 postings. Above that it ends nothing and says so.
5. At the start of every run, an employer that is back in the polling selection gets back
   every posting the rule still holds. With the rule switched off, every such posting
   comes back.
6. The digest gets its own subject bits and blocks: ENDED, NOT CLOSED; RESTORED; HELD; TO
   BE ENDED; and, in a run whose rule raised an error, NO-ROUTE RULE FAILED. The figure
   never enters `report["closed"]` or CLOSED SINCE LAST RUN.
7. The posting card, insights, the dashboard and the API label these postings as ended for
   no route, never as closed.
8. A rebuilt digest of a past run recovers what that run ended, restored and warned about.
9. One settings key, `no_route.enabled` (default true), switches the rule off without a
   deployment.
10. `close_missing`, `reconcile`, `dispatch.py` and the configuration sync are not edited.
11. An error raised by the rule's own code does not stop the run (below, "An error of the
    rule's own code").

The invariant: no posting is ended by this rule while its employer is in the polling
selection. A query over `no_route_event` checks it after each run and must return no row.

### Who qualifies

Exactly the employers `run.unwatched` returns: `employer.enabled = 1` and no source of
that employer with `enabled = 1` and `verified_on IS NOT NULL` (`vedetta/run.py:104-108`).

- Out: an employer with `enabled = 0`, whether or not it has sources. The operator decided
  on 2026-12-24 that disabled employers stay out.
- Out: an employer with an enabled, verified source that is failing, silent, short or
  refused.
- Out: an employer whose source was removed from the watchlist file. The sync is
  upsert-only (`vedetta/config.py:164-188`), so the source stays enabled and is polled.
- So every employer listed in TO BE ENDED is also listed in NOT WATCHED.

**Price:** an employer switched off as a whole keeps its postings open for ever. That
shape of D15 stays unfixed. On 2026-12-24, no such employer held open postings.

### No run-wide health gate

A due employer is ended whatever the other sources did in the same run. There is no gate
on other sources' `error` or `partial` outcomes. The employers concerned have no poll at
all, so other sources' outcomes say nothing about them. And a large board comes back
short often enough that the digest keeps SHORT out of the subject line for that reason
(`vedetta/digest/render.py:249-253`); a gate on it would stop the rule on most days.

**Price:** an ending can fall on a run in which other sources failed. The digest reports
both in the same mail.

### Which runs end postings, and which restore

- Only a run whose own row has `run.trigger = 'schedule'` may end postings or write a
  notice. The trigger is read from the run row (`vedetta/run.py:27-35` stores it), not
  passed in. Manual runs, web runs and the command line's default end nothing and write
  no notice; their state is reported as `not_scheduled`. The scheduled wrapper passes
  `--trigger schedule` (`run-vedetta.sh:116`).
- A scheduled run whose digest will not be sent (a seeding run with nothing new) defers:
  it ends nothing and writes no notice (state `deferred`). Ending waits for the next run
  that mails.
- A run that crashes, or loses its lock, before the end step never reaches it. A lost lock
  marks the run failed as before (`vedetta/run.py:1037-1040`).
- A crash after the end step: the endings and notices are already committed and stay.
  The run row is never `finished`, so its notices count towards no wait, and no digest is
  mailed. The only signal is the non-zero exit, which the scheduled wrapper mails as a
  failure. Recovery is `vedetta digest --run N`, which rebuilds the ENDED block from the
  events.
- A crash after the restore step and before the end step loses nothing: the restored rows
  and their events are committed, and the next run carries on from there. No mail says so.
- The restore step runs in every run, whatever the trigger.
- An error of the rule's own code does not stop the run (below).

**Price:** an ending happens only in a run that mails its digest, so a long period of
seeding or manual runs delays it.

### The wait

- **The anchor** of a qualifying employer is the latest run with a poll row for any of its
  sources, or, when there is none, the latest `last_seen_run` of its postings. A disabled
  source gets no poll row, so the anchor is the last run before the switch-off. Any later
  poll, manual or scheduled, moves the anchor and so resets the count.
- **The unit** is a distinct UTC date (the first ten characters of `run.started_at`) of a
  notice written by an earlier run whose state is `finished` and whose trigger is
  `schedule`, after the anchor. Failed runs and manual runs do not count. Two scheduled
  runs on one date count once.
- **The notice floor.** Notices exist only from the first run on the new code, so the
  count cannot start before it. In that first run nothing is due, and every qualifying
  employer is listed as "1 of 28".
- **The threshold.** An employer is due when its count is at least 28. A run never sees
  its own notice, because it writes it at its end and is not yet finished. With one
  scheduled run per UTC date, which is what the scheduled wrapper does, the first ending
  comes no earlier than the 29th noticed date. When a second scheduled run falls on the
  28th noticed date, it counts that date through the first run's notice and ends the
  employer on that date. The counting rule decides; the printed "d of 28" is capped at 28.
- **Notices.** In every scheduled run that is not deferred, while the switch is on, the
  end step writes one notice per qualifying employer that still holds open postings, after
  that run's endings and in the same transaction. An employer ended in the run gets none;
  a held employer gets one.
- The operator decided on 2026-12-24 on 28 noticed scheduled-run dates. The operator also
  decided on 2026-12-24 that, when the rule is switched back on, the count resumes from
  the notices already written: the off period adds no dates, and an employer already due
  is ended at the next scheduled run, subject to the limit, with no fresh notice period.
- The operator decided on 2026-12-25 how an employer that is disabled and later enabled
  again, still with no route, is counted. While it is disabled it is not a qualifying
  employer, so the end step writes it no notice and it is not ended. Once enabled again
  the count resumes from the notices already written: the disabled period adds no dates.
  An employer already due is ended at the next scheduled run, subject to the limit, with
  no fresh notice period.
- The cohort measured on 2026-12-24 comes due together, as one batch, at the first
  scheduled run after 28 noticed dates.

**Price:** an outage of the monitor itself, or any run that is not a finished scheduled
run, adds no date, so it delays an ending. The wait errs long, which is the safe
direction.

### The limit

- `LIMIT = 750`, a constant in the code (`vedetta/noroute.py`), not a setting. It was
  sized on the measurement of 2026-12-24, so that the cohort found then and the 152
  postings of the earlier D15 case fit in one batch.
- All or nothing: when the open postings of all employers due in a run number more than
  750, the run ends none of them (state `held`), says so in the HELD block and the subject
  bit `no-route limit: nothing ended`, and still writes the notices.
- The day-one alarm: the subject carries `{n} postings without a route` in any run, due or
  not, in which the open postings of all qualifying employers number more than 750. It is
  computed in every run while the switch is on, whatever the trigger, and is not shown
  while the switch is off.
- The operator decided on 2026-12-24 on a limit of 750.

**Price:** a legitimate batch above 750 is held until a commit raises the constant. An
accident below 750, such as a watchlist that lost some of its `verified_on` values, is
caught only by the 28 noticed dates in the digest and by the restore.

### Storage

Two tables are added to `SCHEMA` in `vedetta/db.py`:

```sql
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
```

- "Still ended" is derived, not stored: a posting is held by the rule when an `ended`
  event exists for it whose `run_id` equals its current `closed_run`. Rules 1 and 2 of
  `reconcile` already write `closed_run = NULL` (`vedetta/run.py:385`, `:415`), and
  `close_missing` writes a new `closed_run`; either makes the test false with no edit of
  its own.
- No column is added to an existing table, so there is no `MIGRATIONS` entry: a new
  table needs only `CREATE ... IF NOT EXISTS` in `SCHEMA` (`vedetta/db.py:341-344`), which
  `connect()` runs on every writing open (`vedetta/db.py:407-410`).
- Readers that open read-only can meet a database without the tables; they then answer
  empty.
- `reconcile` and `close_missing` are not edited. `report["closed"]` stays exactly what
  `close_missing` returns.

**Price:** two more tables to carry, and a "still ended" test that every read site has
to apply instead of reading a column.

### Restore before the polls

The restore step runs at the start of every run, after the run's seeding flag is
committed (`vedetta/run.py:635-636`) and before any poll, in its own committed
transaction. With the switch on, it reopens the held postings of every employer that is
in the polling selection again (a source matching `vedetta/run.py:63`), with
`why = 'route back'`. With the switch off, it reopens every held posting, with
`why = 'rule switched off'`. Each reopened posting gets one `restored` event.
`first_seen_run` and `last_seen_run` are not touched.

Because the restore runs before the polls, a returning route re-sights its reopened
postings in the same run, and its poll can close the ones that are gone.

**Price:** while a returned route fails, its stale postings are open again.

**Price, on the adapter that reads `open_keys`:** reopened keys enter `open_keys`
(`vedetta/run.py:192-202`, `:257`). When the top of that adapter's board cannot be read
in full, any of them makes the poll `partial` (`vedetta/adapters/eightfold.py:429-436`,
`vedetta/run.py:328`), so `close_missing` closes nothing for that employer, and the stale
postings can stay open for many runs. This errs toward showing too much.

### Undo

- With the switch: `no_route.enabled: false` in `settings.yaml`. Every run then reopens
  every held posting, ends nothing and writes no notice (state `off`). In state `off` no
  TO BE ENDED block and no day-one alarm are shown; the dashboard says the rule is
  switched off and the count is paused.
- Per employer: give it an enabled, verified source. The next run restores its postings.
- There is no separate restore command.
- There is no explicit "retire now" marker either: the operator cannot end an employer's
  postings by hand ahead of the wait. A marker is an act the operator can forget, and
  forgetting it is exactly the D15 hole.

**Price:** the operator cannot shorten the wait for one employer; only the wait ends
postings.

### A route that comes back changed

When a route comes back with a new source id and new keys, postings come back only under
the existing rule 2 of `reconcile` (exact normalised title and location). Rule 3 creates
a new row tagged as a possible duplicate, and first-seen is not carried across. This is
the same outcome as before this change (`docs/improvements-backlog.md:1075-1090`). The
operator decided on 2026-12-24 that a changed route keeps this identity behaviour,
declared. It is not a release gate.

### Triage and duplicates

- Every open row of a qualifying employer is ended, including rows that carry `dup_of`.
- `dup_of` is neither followed nor changed. Figures count rows.
- Triaged rows are ended like the others and named one by one in the ENDED block. `triage`
  and `triage_event` are untouched.
- A later posting pointing at an ended original cannot arise. Rule 3 searches only the
  same employer (`vedetta/run.py:421-424`). Postings are created only by a poll. The
  restore runs before the polls, so an employer that is polled again has had its ended
  rows reopened before any new row of its own can be created. `dedupe` also stays within
  one employer (`vedetta/dedupe.py:120`). The one exception is a run whose restore step
  failed (below).
- If a cross-employer `dup_of` pointer exists in the data, it can point at an ended row,
  exactly as it can already point at a closed one.

### Reporting

- Subject bits: `{n} ended (no route)`, `{n} restored`, `no-route limit: nothing ended`,
  `{n} postings without a route` (the day-one alarm), and `no-route rule failed`.
- Blocks: NO-ROUTE RULE FAILED and ENDED, NOT CLOSED after CLOSED SINCE LAST RUN; RESTORED
  and HELD after ENDED; TO BE ENDED after NOT WATCHED, listing each pending employer with
  "listed on d run days of 28".
- The dashboard and the agent interface list the 50 most recent batches.
- The ENDED block says that these postings are not in CLOSED SINCE LAST RUN because the
  employer did not withdraw them, and how to bring them back.
- At the read sites (posting card, insights, dashboard, API), a held posting is labelled
  "Ended: no route", never "Closed". The open counts need no edit: they become right
  because `closed_run` is set.
- A rebuilt digest reads the events and notices of that run. It does not reproduce: a
  manual, deferred or `off` run's live TO BE ENDED block (no notices were written), the
  day-one alarm, or a failure of the rule.
- A restore in a run whose digest is skipped is visible only on the dashboard and in a
  rebuilt digest of that run.

### An error of the rule's own code

The operator decided on 2026-12-24 that an error raised by the rule's own code does not
stop the run, and that the run says so.

- Any `Exception` raised by the restore step or by the end step is caught at their two
  call sites. `Exception` only: `runlock.LockLost` is a `BaseException` on purpose
  (`vedetta/runlock.py:80-86`), so a lost lock still stops the run, as do
  `KeyboardInterrupt` and `SystemExit`. Nothing outside the two calls is wrapped.
- The failing step is rolled back before anything else, so nothing is half done. Each step
  commits once, at its end, and nothing else is uncommitted at either call site, so the
  rollback discards only the rule's own writes.
- After a failed restore, the end step is skipped: in that run the rule ends nothing,
  restores nothing and writes no notice.
- After a failed end step, nothing is ended and no notice is written. The operator decided
  on 2026-12-24 that a restore already completed before the polls stays when the end step
  later fails in the same run: it was committed, the polls have already re-sighted on it,
  and undoing it after the polls would undo their work too. The digest shows it in
  RESTORED, next to the failure.
- The run polls every source and is sent exactly when it would have been sent otherwise.
  It finishes `finished`, with exit status 0. The digest carries the subject bit
  `no-route rule failed` and the NO-ROUTE RULE FAILED block, naming the step and the
  error.
- The switch is read strictly. An absent or empty `no_route`, and a mapping without
  `enabled`, is on. A bare `no_route: false` or `no_route: true` is read as the switch.
  Any other value that is not a mapping, and an `enabled` that is not true or false, is
  read neither as on nor as off: the run reports the rule failed at the restore step,
  ends nothing and restores nothing, and the dashboard says so, until the settings are
  corrected. The operator decided this on 2026-12-25.
- In a run whose rule failed, the day-one alarm (`{n} postings without a route`, when the
  total exceeds the limit) is not shown in the subject; the failure bit and block are
  shown instead.

**Price:** such a run adds no date to any wait. A rebuilt digest cannot show the failure,
because nothing of it is stored. In a run whose restore failed, an employer whose route
came back is polled while its rows are still ended, so rule 3 can point a new row at an
ended original, insights can pair them as a repost, and the invariant query returns rows
for that run, until the next run whose restore succeeds.

### Declared limits of the code

- A hand-typed `vedetta run --trigger schedule --stdout` can end postings and only print
  the digest (`vedetta/cli.py:132-138` returns before dispatch). The record is
  `no_route_event`, the dashboard and `vedetta digest --run N`.
- The `why` value `employer switched off` in the comment of `no_route_event` is never
  written, because disabled employers are out. The comment is kept as is.
- The configuration sync runs outside the run lock. An employer that gains a route after
  the restore step of a run is not qualifying at that run's end step, and its rows ended
  earlier stay ended until the next run's restore, so the invariant query can return rows
  for it after that one run. No code change; if the same employer still returns rows after
  the next run, it is a defect.
- A route lost while a run is going (the sync switches a source off after its poll, in a
  scheduled run) lists the employer in that run's TO BE ENDED, "1 of 28", but not in its
  NOT WATCHED, which is read before the polls. The notice that run writes counts for
  nothing in the wait, because the run itself is the employer's anchor: the next run lists
  the employer in both blocks, again as "1 of 28".

## Why

The ADR-0012 principle, "showing too much is the safe direction", is kept where it can
still be corrected and given an exception where it cannot. Where no route exists, an open
posting will never be corrected by evidence, so leaving it open is not showing too much
but showing something false for ever. The safe direction is kept in three ways: a wait
that errs long, a label that is never "closed", and a restore that brings every held
posting back as soon as a route returns or the rule is switched off.

## Consequences

- The open counts in the dashboard, insights and the API stop including postings of
  employers that nobody polls, after 28 noticed dates.
- What stays unfixed: employers switched off as a whole; sources removed from the
  watchlist file (they stay enabled and polled); sources that are enabled and verified
  but silent, refused or failing for months, which close nothing.
- The first batch, the cohort measured on 2026-12-24, is expected to come due together,
  as one batch, below the limit of 750.

## What is not proven

The tests are in `tests/test_no_route.py`, with mutants in
`tests/mutations/no_route.toml`. Two limits of their coverage are known:

- An enabled, verified source could wrongly be treated as no route in two ways: "no `ok`
  poll lately" or "no poll in this run". Only the first is covered by a mutation the tests
  must catch. The second is a case of the test, but no mutation shows that the test can
  fail on it.
- The case of a source that errored for many runs and was then switched off is tested with
  the switch-off on the date of the last of those runs, not on the following date.

## Acceptance by the operator

The operator accepted the three values below, in writing, on 2026-12-24.

> Accepted: **28 noticed scheduled-run dates**; **a limit of 750**; **disabled employers
> out**. Accepted by: the operator. Date: 2026-12-24
