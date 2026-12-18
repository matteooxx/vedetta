# ADR-0020 — No second translation layer: `RawPosting` is the layer, and what is built instead is a loud boundary and a record-and-replay tool

**Date:** 2026-12-08
**Status:** Accepted. Built, in eight commits on the branch `confine-rumoroso`
(`0f4cb67` to `f9ab362`); **deployed 2026-12-09** (`c18f2bf`).
**Operator question:** should there be a virtual layer between what the sites or APIs
give and vedetta, to make adding a source and maintaining one easier?

The operator named two pains: adding a source, and a site changing shape under an
adapter that was working.

## Context

Nothing in vedetta reads a platform directly except the adapters. Each adapter speaks
to one hiring platform and returns what the platform said, plus a stable key, as a
`RawPosting` (`vedetta/adapters/base.py:110-121`); it never decides whether a posting is
interesting (`base.py:6-7`). The runner takes it from there. Five adapters exist:
Greenhouse, SmartRecruiters, Workday, Ashby and the sitemap path.

So the layer the operator asked about already exists, and the question that needs
answering is whether a second one - one that would make the per-platform code shorter or
the per-site work configuration - is worth building. Before answering, the code was read
for what silently goes wrong when a platform changes shape, because that decides what
the second layer would have to protect. The cases found included six that failed in
no visible way: a record without its key was recorded under the text `"None"` and
merged into the others; a key that stopped identifying one opening merged openings into
one another with no note; a poll none of whose items could be placed read `ok` and let
every posting of that employer be closed; a listing whose keys all changed closed what
had also changed title or location; job pages read and not recorded vanished without a
word; and a platform that stopped sending a field made poorer postings with no sign of
it.

## Decision

**No second translation layer is built.** `RawPosting` is the layer. What is built
instead, in this order:

1. A **capture seam** (`vedetta/adapters/capture.py`, `Adapter.transport` at
   `base.py:154`): `vedetta run --record DIR` writes one capture per source, and
   `vedetta replay DIR` runs the current adapters on those captures with no network and
   no database, saying whether they make the same thing as before. Captures hold real
   employer data, so they are kept on the PC outside the repository and ignored by
   `.gitignore` (`*.vedetta-capture.json`).
2. **Contract tests** over the adapter registry (`tests/test_adapter_contract.py`): a
   response of the wrong shape raises and never returns `[]`; a well-formed empty
   listing stays empty; an adapter imports only the standard library, `httpx` and its
   siblings; a response where every record lacks its key raises.
3. **Three adapters made loud**: Greenhouse and SmartRecruiters count a keyless record
   and raise when every record is keyless; the sitemap adapter counts the job pages it
   read and could not record, and raises when pages were read and nothing at all came
   back.
4. **A guard in the runner**, `vedetta/boundary.py`, called from `run.poll`
   (`run.py:239-241`): R1 and R2 make the poll an `error`; R3 records it `partial`, once;
   R4 only adds a note. Its rules and their numbers are in
   `docs/adding-an-adapter.md`, section 7.
5. **The contract written down** in the docstring of `Adapter.fetch` and in
   `docs/adding-an-adapter.md`.

## Why

**A mapper would express only the cheapest lines, and would have one user.** The
per-record mapping of an adapter is the short part of it: Greenhouse's is a loop of a
dozen lines (`greenhouse.py:62-86`). What costs is key policy, the judgement of what a
location is, and deciding what to do when a field is missing - none of which a mapping
language expresses, and each of which is a decision that has to be read in Python next
to the request that produced it.

**A neutral file format is wrong because the boundary is two-way.** `known_keys` and
`detail_budget` flow *into* `fetch` (`run.py:227-232`) and decide which requests are
sent: SmartRecruiters, Workday and the sitemap adapter send a second request only for a
posting not on record, and stop at the budget. A one-way "collect, then translate" split
cannot say that.

**Per-site selectors are the breakage the operator wants less of.** The sitemap adapter
already declines to guess a posting from a page's HTML (`sitemap.py:314-320`), because a
posting with an invented title looks right. Selectors would reintroduce exactly that,
and break on every redesign.

**No existing adapter migrates.** `backfill.py` copies the Greenhouse text formula
(`backfill.py:58`), the text is not part of `content_hash` (`base.py:123-129`), so a
migration could drift unseen behind a proof made of keys and hashes; and `reread.py`
depends on the internals of the Workday and SmartRecruiters adapters.

**The two pains are met where they hurt.** For a site changing shape, the detection
moves from "nothing" to a FAILED, SHORT or NOTE line on the first poll that carries it,
and the repair moves from "fetch by hand, edit, hope" to "record, fix, replay, compare
keys and hashes", with no new request. For adding a source, an existing platform is
already configuration only, and a site that publishes schema.org `JobPosting` is already
configuration only through the sitemap path; for a new platform the cost is judgement
and measuring real responses, and what is added is that the measuring happens once, the
loud-failure tests run without being written, and a runtime guard catches key mistakes.
**The adapter file itself is no shorter.**

## What was rejected, and at what price

| Rejected | Price paid for rejecting it |
| --- | --- |
| A declarative mapping engine | Field mapping stays in Python, one file per platform |
| A neutral format on disk between collecting and translating | Collection and translation still run in one process today |
| Splitting adapters into a collecting half and a translating half | A one-line hook in `Adapter.client()`, which every poll goes through; and Workday captures compare `published_at` and the content hash only on the day they were recorded, because it counts "posted N days ago" from the day the adapter runs (`workday.py:411-427`, `capture.py:75`) |
| Putting the guard in the adapters | The guard runs after `fetch` and is generic, so it cannot see what an adapter swallowed - which is why rule 4 of the contract exists, enforced in three adapters when this was decided and in all five now |
| One severity for everything | R1 and R2 fail the poll; R3 is a note and records the poll `partial`, which the digest shows as SHORT; R4 is a note. Postings recorded during a field drift stay thin |
| Migrating the existing adapters onto a new shape | None. Three adapters gain loud handling of records they already dropped or mis-keyed; for every other record their output is identical, proven by replay |

### The case against this decision, at full strength

The operator asked for a translation layer and gets a guard and a tape recorder. If the
future is many *sites* rather than a few platforms, a selector-based layer would make
each new site configuration only, and this gives that up. The five adapters each keep
their own way of flattening an advert's HTML (`greenhouse.py` `_unescape`,
`sitemap.py` `_plain`, and the others) and three hand-written re-sighting loops
(`smartrecruiters.py:61-63`, `sitemap.py:120-121`, `workday.py:101-103`); that
duplication may be exactly the maintenance cost the operator feels, and this leaves all
of it. It also adds new ways for a poll to fail and new notes to a digest whose authors
already warn against noise. And it puts real employer data on disk on the PC.

The answer, and its limits. Selectors are the per-site breakage on redesign, and the
sitemap adapter already refuses that road for a reason. The duplicated loops cost nothing
until one is changed, and unifying them touches `_read_entry`, which `reread` depends on.
R1, R2 and the adapters' raises fail only where recording would merge or close real
postings, or where a broken source would read as an empty board - and today that happens
with no failure at all. Every note was measured against current data before it was
switched on (below). Captures are written only by an explicit flag, on the PC, outside
the repository, on the operator's decision of 2026-12-07. What the answer does not
remove: the duplication is still there; the first new site without schema.org costs the
same as before; and the capture directory is a place where real data lives, kept out of
the repository by a rule that a copy renamed by hand escapes.

## What was measured

Each rule was measured on current data before it was switched on, read-only on a copy of
production or on the captures of the first record run (2026-12-08: 35 sources recorded,
and replayed the same day, 35 of 35 identical).

- No stored key is empty or `"None"` among 716,072 sightings.
- Of 2,708 past polls of a source with keys on record, none had zero overlap with that
  source's earlier keys; the nearest had 24 of 64 known. So the key-change floor is 2,
  the minimum.
- R4 was simulated over 1,268 past polls that created a posting, for histories of 5, 10,
  20 and 50 by minimums of 1, 2, 3, 5 and 10: it fired on no poll for any field in any
  cell. The numbers 5 and 1 were taken by the plan's rule, **not** because the data
  showed an edge. Its cost on a copy with 40 sources and 724,076 sightings is 14.6 s for
  a whole run; the operator was shown that and chose to build it on every poll.
- After all steps, replaying the 35 captures: 32 identical and 3 differing, the three
  sitemap sources that read pages yielding nothing, in their notes only; the guard
  refused none and marked none.

## Consequences

- **A source can now fail where it used to read `ok` or `empty`.** That is the point, and
  it is a cost: R1 can raise a false alarm on a platform whose listing repeats a posting
  across pages, and a poll can be recorded `partial` for a day because a small board
  turned over.
- **New lines can appear in the digest.** The sitemap note recurs daily for a page that
  stays dead; the operator decided on 2026-12-08 that it stays a NOTE and does not become a
  FAILED above a count, the alternative and its price being on record in D26. The residuals of each rule are recorded one by one in
  `docs/improvements-backlog.md` (D20 to D30), stated rather than hidden.
- **Two silent cases remain:** a platform that changes the *format* of a value that is
  still present, and a key whose *meaning* changes while the field stays. The guard
  cannot see either. SmartRecruiters losing its advert body is also invisible, because
  its text always carries labels beside the title.
- **The Sample button in the web interface calls `fetch` directly**
  (`vedetta/web/app.py:239`), outside `run.poll`, so the guard does not cover it.
- **A new adapter is covered the moment it is registered**, and needs two edits in the
  tests on purpose (`docs/adding-an-adapter.md`, section 10).
- **Deployed on 2026-12-09.** A second real run, on a different day, was the final check: its
  outcomes per source were to match what `replay --guard` predicted. Done on 2026-12-09: the
  captures of 2026-12-08, replayed with the deployed code, predicted the outcome of run 90,
  the first scheduled run on it, for 34 of its 35 sources; the guard refused none and recorded
  none partial. The 35th, a Workday source, answers some polls and refuses others with a bot
  challenge: refused in run 89, it answered the capture taken later on 2026-12-08 and was
  refused again in run 90. The site's answer differed, not the code's reading of it: a capture
  of the same source at 02:31 UTC on 2026-12-09 holds that refusal (a 429 marked as a
  challenge), and the deployed code reads it as the same error.

## What is not precluded: collecting from another machine

A capture is a complete, database-free record of what a site said plus the inputs of the
poll. "Collect anywhere, translate on the NAS" has the shape of `record` there and
`replay` here, with one difference: `record` today is a full poll with a database, and a
remote collector would need the source's known keys and detail budget sent to it, since
they decide which requests are made, and its open keys, which decide whether the poll is
whole. What keeps that door open: the adapters import no database and no configuration,
and the contract test enforces it (rule 5; `docs/adding-an-adapter.md`, section 6), at
the level of imports only: it does not see a file read, an environment variable, or
anything handed in through `source`; the
guard lives on vedetta's side of the boundary, in `boundary.py`. None of that remote path
is built.

What would close it: translation that reads the database or local files; the runner
reading adapter internals in the poll path; turning `known_keys` into a database handle.
One soft dependency exists today: Workday's `date.today()` ties translation to the clock
of the machine that translates. Stated, not fixed.
