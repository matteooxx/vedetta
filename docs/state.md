# Current state

**Last updated:** 2026-12-28 (thirty-fourth revision — the no-route rule is deployed on 2026-12-26 and has run on the scheduled run since: production runs `7c13455`; the thirty-third revision, of 2026-12-25, recorded it as built, not deployed, with production on `fc0148e`, the deployment of 2026-12-24 with the two indexes for D47 and D48; the other paragraphs about production keep the date they were true, 2026-12-23, 2026-12-22, 2026-12-10, 2026-12-09 and 2026-10-09)

## Phase

**All four design steps are complete, the first release is deployed, and the project
is published** at `github.com/matteooxx/vedetta` under MIT. It is now in operation,
and the work ahead is breadth (more adapters) and tuning (the rule file), not design.

**In production since 2026-12-26:** `7c13455`. On 2026-12-09, `c18f2bf` was deployed in
three stages - D19, then D15 with per-source identification, then the adapter boundary
branch - with no schema change (changelog, 2026-12-09). Every change in the list below
is deployed, and so is the run lock that lasts a long run, which came after it; the
first scheduled run on it finished cleanly. On 2026-12-10 the two `/health` changes
followed: the integrity check reused for 15 minutes with its age in the answer,
deployed between 10:26 and 10:31 UTC, then nothing opened on the database file on the
request path, `53a015a`, deployed between 12:18 and 12:22 UTC with a snapshot and a
rollback image taken first (changelog, 2026-12-10). D32's first point and D34 stay open.
From 2026-12-18 to 2026-12-22 seven more deployments followed, by the same procedure
(changelog, 2026-12-22): the Eightfold walk read again after a snapshot switch, with
the 1.0 s pace (D31); D35 and D36; the read verbs of the agent interface, which no
agent can call while no gate is installed (D33); the Eightfold walk's trace; a run's
elapsed time from its stamps; the optional AI review, switched off, its three tables
empty; and a failed first poll no longer counted as seeding, so its run is mailed.
On 2026-12-23 one more followed, by the same procedure (changelog, 2026-12-23): a
rebuilt digest files each posting of a past run as the run did, source by source, and
`vedetta digest --list` and the API's `runs` count seeded postings by the same rule
(D45). No schema change. On 2026-12-24 one more followed, by the same procedure
(changelog, 2026-12-24): the two indexes below, the only change in `SCHEMA`, at `fc0148e`.
On 2026-12-26 the no-route rule below was deployed, `7c13455` (changelog, 2026-12-26).

**Built on 2026-12-23, deployed on 2026-12-24:** two indexes in `SCHEMA`,
`sighting_posting` on `sighting(posting_id)` and `posting_first_seen` on
`posting(first_seen_run)`, for the rebuild of a past run's digest and the counts of
`vedetta digest --list` (D47's road (a), and D48; changelog, 2026-12-23). The first
`connect` after a deploy builds them; D47 says which process that is and what the others
see meanwhile. In production that was one `vedetta digest --list` run by hand right after
the deployment, away from the daily run: the database went from 45 objects to 47, and the
listing from about a minute on 2026-12-23 to 4.6 s once they were built (D48).

**Built on 2026-12-25, deployed on 2026-12-26:** the no-route rule of ADR-0022 (backlog
D15). A scheduled run ends the open postings of an enabled employer
with no enabled, verified source after 28 distinct run days of notice, at most 750
postings in one run, and a route that comes back (or `no_route.enabled: false`)
restores them at the start of the next run. It adds two tables, `no_route_event` and
`no_route_notice`, and the digest blocks TO BE ENDED, "ENDED, NOT CLOSED", RESTORED, HELD
and NO-ROUTE RULE FAILED. It has run on the scheduled run since its deployment, switched
on: the settings in use carry no `no_route` key, and the rule is on when the key is
absent. On the scheduled run of 2026-12-27, the first with the rule, the digest listed
five employers without a route as "to be ended"; it ended nothing and restored nothing,
as designed, because nothing is ended before 28 distinct dates of finished scheduled
runs of notice (changelog, 2026-12-25 and 2026-12-26).

**What changed in the code since the 2026-10-09 revision, as of `c3482da` (2026-12-08):**

- Six adapters are registered (`ADAPTERS` in `vedetta/adapters/__init__.py`): Ashby,
  Eightfold, Greenhouse, sitemap, SmartRecruiters, Workday. Eightfold was added on
  2026-12-08; a trial against the real board on a copy of the data, 2026-12-09, polled
  it whole twice, both `ok` (changelog); it was deployed on 2026-12-09, and its source's
  watchlist entry was applied the same day. ADR-0019 (per-source identification)
  and ADR-0020 (no second translation layer) are accepted; both were deployed on
  2026-12-09.
- The runner guards the adapters' output (`vedetta/boundary.py`): a collapsed or
  unplaceable listing is an `error`, a lost key continuity records the poll `partial`,
  and field drift adds a note. The poll outcomes are `ok`, `empty`, `partial` and
  `error`. The five adapters with a platform key (Ashby, Eightfold, Greenhouse,
  SmartRecruiters, Workday) count records without one, mark the listing incomplete, and raise when no
  record has one; the sitemap adapter, keyed by URL, counts the job pages it read and
  could not record, without marking the listing incomplete.
- `vedetta run --record DIR` captures what a poll received, and `vedetta replay DIR`
  (with `--guard`) runs the current adapters over those captures with no network and no
  database. The commands also include `backfill-text` and `reread-text`.
- `docs/sources-runbook.md` is the guide to adding a source, reading a digest line and
  repairing a broken source; `AGENTS.md` holds the standing rules for working in the
  repository. The suite is 1014 passed, 4 skipped, 4 xfailed.
The publication is the test ADR-0013 set for itself in the first week: generic and
publishable from the first line, not retrofitted. Nothing had to be torn apart to do
it, which is the answer. The private half — one machine's layout, one person's
targeting rules — stays on the server and is not in the repository.

Design, step A of four. The method is A → B → E → D (ADR-0004):

| Step | What it is | Status |
| --- | --- | --- |
| **A** | Constraints-first: define the platform envelope the NAS imposes | **Done** — `private-ops/vedetta/01-platform-envelope.md` |
| **B** | Working backwards: press release + FAQ, to cut scope | **Draft 1 complete** — `working-backwards.md`. Five open items before it becomes the plan |
| **E** | Event storming: domain events → entities → schema | **Complete** — `data-model.md`: 16 domain events, 11 tables, reconciliation rules, three configuration files |
| **D** | Walking skeleton: thinnest end-to-end slice, deployed | **Complete and running.** Dataset, snapshot task, container, cron job. Verified live; details in `actions/LOG-20261007-08` |

C (funnel interview) is held in reserve: if B leaves gaps, the gaps get targeted
questions rather than a full interview.

## What is known about the app

A job-search monitor: it watches the careers pages of employers the operator cares
about, detects new postings, and emails him about them.

The reframing that came out of brainstorming: the operator is not missing a way to
find or to apply for jobs — he has a mature, hand-maintained process for both. He
is missing **the watch**. So this is a sensor feeding an existing workflow, not a
replacement for it. Details in `brainstorm/S01-problem-and-design-tensions.md`;
the personal targeting rules it has to apply are digested privately in
`private-ops/vedetta/02-targeting-rules-digest.md`.

Technical feasibility of the core mechanism was probed live and holds: the hiring
platforms tested answer unauthenticated requests with clean JSON carrying stable
posting IDs and publication dates, so no headless browser is needed. Evidence in
`actions/LOG-20261006-03-ats-feasibility.md`.

## What is decided

| ADR | Decision |
| --- | --- |
| 0001 | Documentation system: handbook-style, one file per decision and per action |
| 0002 | ~~Location: PC canonical, mirrored to the server~~ — **superseded by 0015 and 0017**: the server is the only copy |
| 0003 | Language: English for documents, Italian for conversation |
| 0004 | Design method: A → B → E → D, with C in reserve |
| 0005 | Sources: employer careers pages only in the first release, via per-platform adapters |
| 0006 | The app labels deterministically; no model call inside it, and no fit verdict. Amended by 0018 |
| 0007 | Existing trackers are read one-way; the app never writes to them |
| 0008 | One email digest per day at a fixed hour; silent first run; nothing ever hidden |
| 0009 | The project is named **Vedetta** — the lookout who sights and signals, and does not decide |
| 0010 | The trackers reach the server as a synced copy whose tables the app parses |
| 0016 | A web interface as a Custom App; the configuration files stay the single source of truth |
| 0011 | `ats-scrapers` is a reference implementation and discovery aid, not a dependency |
| 0012 | **Redundant by design** — every technique runs, disagreements are surfaced, silence is impossible |
| 0013 | **Generic from the first line** — mechanism in code, the case in configuration; publishable |
| 0014 | The server is the only host; AI is an optional external worker. Amends ADR-0006; amended by 0018 |
| 0015 | The PC copy is temporary; the server becomes the only home. Supersedes part of ADR-0002 |
| 0017 | Published under MIT with the documents; pushed from the server by a deploy key; nothing publishes automatically |
| 0018 | An optional AI review on a page of its own: the model marks, the code adds up. Amends 0006 and 0014. Built; deployed 2026-12-21, switched off: off unless `config/review.yaml` exists and switches it on, and in production it does not exist |
| 0019 | Per-source identification: honest User-Agent by default, a browser string only where a source names it, always on the record. Built and deployed 2026-12-09; enabled on no source |
| 0020 | No second translation layer: `RawPosting` is the layer; a loud boundary and record-and-replay are built instead. Built; deployed 2026-12-09 |
| 0021 | Agents operate Vedetta through `vedetta api v1`, a versioned JSON command group reached only through a gate on the host; Phase 1 is the read contract (`agent-interface.md`). Accepted 2026-12-15; being built in the repository; the read verbs deployed in the image 2026-12-20, the gate not built, nothing installed on the host; conditional on E1, not confirmed |

## What is proposed but not yet decided

These came out of step A and need the app idea, or an operator ruling, before
they can become ADRs. They are listed in full in the platform envelope:

- ~~Which port the app binds, and whether it is tailnet-only or also LAN-visible~~ —
  **settled:** bound to localhost only and published over the private network. Never
  the LAN, never the public internet
- ~~Whether the app holds data the operator would miss~~ — **settled:** yes. The
  triage decisions cannot be rebuilt by polling again, which is why the dataset has
  its own daily snapshot and why every schema migration is additive only
- Whether the app holds data the operator would miss, which decides how hard the
  export path has to work — **there is no off-site backup of this NAS**
- Whether the app needs outbound internet access or any third-party credential
- Resource ceiling (the envelope proposes a default; it is not binding yet)

## Where to look next

`competitive-review.md` compares Vedetta against JobOps, Huntr, Teal and JobFunnel.
**Five of the six approved items are in place**: Signals, saved views, the triage
ladder, the technology comparison, and repost and staleness detection. Mailbox reading
was built and then removed at the operator's request. Salary extraction was declined —
the EU directive is not live on any European portal yet.


`improvements-backlog.md` holds the proposed improvements in priority order (the B and C
series, and the D series found since, to D49). Six adapters are written — Greenhouse,
sitemap, SmartRecruiters, Workday, Ashby and Eightfold - all six in production as of 2026-12-09. As of 2026-10-09, four of them were in use,
covering 36 confirmed sources across 39 employers; the current count is not in the
repository. As of that date, next were **B2b** (country-less schema.org
addresses slipping past the location exclusions), **B3** (showing which rule produced
an exclusion and on what text), and a decision on the three large boards deferred for
request-volume reasons.

## Immediately actionable

1. **Nothing is blocked.** Mail needed no credential in the end: the digest is
   delivered through the machine's own mail configuration, which already works and
   already sends the server's alerts. The mail path holds no secret of any kind —
   nothing to create, rotate or leak.
2. **Three queued digests are waiting for the next scheduled run** to deliver them:
   runs 18 and 19, rebuilt after the fact because they were never reported, and run 20,
   queued normally. Delivery is the runner's job and it retries, so this needs nothing
   doing — it is noted because an unsent digest is the one failure the reader cannot
   discover by reading their digests.
3. **Decide what to do about the older unreported runs.** `vedetta digest --list` names
   nine runs that found postings and reported none; seven are from the enrolment days,
   483 workable postings between them, and they are better left as database history than
   mailed as news. The operator may disagree, and one command each rebuilds them.
   On 2026-12-23, after D45 was deployed, it named six of 104 finished runs, where it
   had named eight before that deployment: runs 4 and 14, every posting they first saw
   seeded, now read "nothing to report".
4. **B8, B9, B10 and B2b are all done** (2026-10-09). The location rules now reach
   everything the platforms give them anything to work with: 21 of 415 workable
   postings have no location verdict, down from 184 of 416, and 16 of those 21 have a
   location field reading "N/A" or "LOCATION".
5. **Nothing is blocked.** The remaining backlog is B3, C1b, C2, C4, C5, C6 —
   convenience and polish, none of it load-bearing. B2b, B8, B9, B10, B11, C3, C7 and
   C8 are done.

## The method that is worth keeping

The twentieth revision changed how postings are judged, which is the most dangerous
kind of change here: it can exclude a posting the reader would have taken, and an
exclusion is silent by nature. So the change was **predicted against the live database
before it was allowed to touch it** — every open posting judged under both the old and
the new configuration, the moves counted, and every posting that would go from workable
to excluded listed individually with the reason that decided it.

That run found five defects the test suite had passed, one of which would have let a
whole continent in. It cost one script and two minutes. Any future change to the
judging rules should do the same thing, and the script is worth keeping for it.

## The lesson from the eighteenth revision

Redundancy was designed across the adapters, where two platforms can disagree about a
posting and the disagreement gets surfaced. It was never designed across the two ways a
run can start, and that is exactly where the project's own cardinal failure got in: a
run from the interface recorded 117 postings and queued no digest, so the postings
stopped being new and nobody was ever told. It was found by chance, while checking that
a notice rendered.

Two things follow, and they are worth applying to whatever is built next here:

- **A second opinion has to cover the paths, not only the data.** Two sources agreeing
  about a posting is worth nothing if one of the two routes through the code silently
  skips the step that reports it.
- **Duplicated logic is the vector.** The digest code was correct throughout. One of its
  two callers simply never called it, and a unit test suite of 180 tests could not see
  that, because every unit worked. The fix was one shared function, and the test that
  would have caught it is a test of the wiring.

## The lesson from the nineteenth revision

Both of these are about tests, and both cost real data rather than time.

- **A test can only confirm a format it did not invent.** Two of them failed this way
  in two days. A reader of `blocked_by` was written to parse JSON, and its test wrote
  the row itself, in JSON, and passed — the application stores a `"; "`-joined string,
  so it raised on the first real database. Then a duplicate finder was keyed on
  employer, title and URL slug, and its test gave the two openings *different* slugs,
  so it never asked the question the implementation got wrong: Example Alder posts
  one title in several cities under the same slug, and that version would have folded
  real openings together.
- **A flag that disables a safety behaviour must be set deliberately, never inferred.**
  `partial` blocks closures, which is correct. The first version inferred it from any
  adapter note existing, and the sitemap adapter has a note it emits on every single
  run. Example Alder would never have closed a posting again — silent, permanent, and
  exactly the failure class this project is organised against, arriving inside the fix
  for another one.

The pattern across both revisions: the mechanisms here are sound and the wiring between
them is where the losses come from. Four defects in two days, every one of them at a
join — two callers of one function, two meanings of one flag, two formats for one
column, two rows for one job.

## Open risks carried from the platform

- The NAS has **no off-site backup**. Local ZFS snapshots are the only recovery
  window. Any app that accumulates data the operator cares about needs its own
  export path, designed in, not bolted on.
- Custom cron scripts for existing apps live on the single-disk boot pool, whose
  SSD is near end of life. A new app should keep its scripts on `tank` instead.
- The platform has a recurring Docker image-store corruption failure mode (F-27)
  which has repeatedly cost locally built images their tags. It is now
  automatically recovered, but a new app's deploy design must survive it.
