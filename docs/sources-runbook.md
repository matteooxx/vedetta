# Sources runbook: adding a source, reading a signal, repairing one

**Date:** 2026-12-08. **Question this answers:** how do I add a source, or repair one
that broke, correctly and so that it stays stable - without having seen how this was
built?

Written against `6f27035`; its file:line references were re-checked at `c3482da` on 2026-12-08. Every command, flag, key and message below was read in the
code at that commit; where a line number is given it is the one to open, and if it has
drifted the behaviour is what to check. What an adapter must do is in
[`adding-an-adapter.md`](adding-an-adapter.md) and is not repeated here: this file is
about the procedure around it. The reasons are in
[`decisions/ADR-0020-no-second-translation-layer.md`](decisions/ADR-0020-no-second-translation-layer.md).

Every example uses invented names and `.invalid` hosts. Keep it that way: this
repository is public (ADR-0013).

## 0. Three standing rules

a. **Nothing is tried against production.** Every trial is a run on a coherent copy of
   the database and the configuration, with `--stdout`, which prints the digest and
   returns before anything is queued or sent (`cli.py:132-138`). A coherent copy of
   the database is not a file copy: it runs in WAL mode (`db.py:18`), so the `-wal` file
   carries committed data. Copy with SQLite's own backup, which reads a consistent
   snapshot and is safe while the database is in use. Before any `run` on a copy, read the
   `database :` line `init` prints and confirm it is the copy:

   ```sh
   python -c "import sqlite3; s = sqlite3.connect('file:SRC.db?mode=ro', uri=True); d = sqlite3.connect('DEST.db'); s.backup(d); d.close()"
   ```

b. **Captures hold real employers' data.** They live outside the repository and are
   never committed. The `.gitignore` rule `*.vedetta-capture.json` is a net under that
   rule, not the rule: it does not catch a capture that was renamed
   (`adding-an-adapter.md` section 8).

c. **A change to an adapter or to the guard is proven twice, and its author does not
   approve it.** Once by replay on captures (section 3 below), and once by tests, each
   of which was shown to fail when the thing it guards is broken (apply the breaking
   change on a copy of the file kept beside it, see the test go red for the right
   reason, restore from the copy). Someone who did not write the change reads it and
   repeats some of those mutations.

## 1. Which case are you in

| What you observe | Section |
| --- | --- |
| A new employer, on a platform the code already supports (greenhouse, smartrecruiters, workday, ashby, eightfold, sitemap) | 2 |
| A platform with no adapter | 5 |
| A digest line for a source changed: FAILED, SHORT, NOTE, EMPTY or SILENT | 3 |
| A source answers `ok` and nothing is wrong in the digest, but it returns fewer or poorer postings than the site shows | 3, last row, then 4 |
| You are about to switch off an employer's last enabled, verified source, or a digest shows TO BE ENDED, "ENDED, NOT CLOSED", RESTORED, HELD or NO-ROUTE RULE FAILED | 3.2 |

The last case has no line to read, by definition. The guard (section 3) exists to turn
the cases it can recognise into lines; what it cannot see is listed in
`improvements-backlog.md` D28 and in the consequences of ADR-0020. The way to find
it is to compare the source's count with the site by hand, and to read the capture
(section 2, step 4).

## 2. Adding a source on a supported platform

### 2.1 Find the platform and the identifier

Open the employer's public careers page and look at where the postings actually live: the
address of a posting, or of the frame that lists them, names the platform and carries the
identifier. What the identifier is, per platform, from the adapters:

| `platform` | `identifier` | Extra keys |
| --- | --- | --- |
| `greenhouse` | the board name (`greenhouse.py:31`) | none |
| `ashby` | the board name, used exactly as written, a dot included (`ashby.py:44`) | none |
| `smartrecruiters` | the company identifier (`smartrecruiters.py:38`) | none |
| `eightfold` | the tenant alone, the `<tenant>` of `<tenant>.eightfold.ai`; the address is built from it and `endpoint` is not read (`eightfold.py:628-652`) | `domain`, required: the employer's own domain as the board knows it, a bare host with a dot (`eightfold.py:642-651`). Every poll reads the whole listing and a first-request 429 is asked once more: see `adding-an-adapter.md`, "If the platform is `eightfold`". The board serves its listing as a snapshot replaced every ten minutes, with no old and new answers interleaved at the hour of the daily run (measured 2026-12-16). Built 2026-12-17, deployed 2026-12-18: a walk that sees a switch (a new `count` on 16 answers in a row) reads the listing again from the top on the new snapshot, once, and its note says so (backlog D31) |
| `workday` | any non-empty label for the tenant | `endpoint`, required: the full list URL ending in `/jobs`; the tenant and the site name are two strings that cannot be guessed (`workday.py:70-75`, module docstring) |
| `sitemap` | the host, used to find `/sitemap.xml` when `endpoint` is not given (`sitemap.py:156-158`) | `job_url_pattern`, required (`sitemap.py:83-87`); optional `job_url_exclude`, `sitemap_include`, `sitemap_exclude`, `language` (default `en`) (`sitemap.py:58-60`, `89-95`) |

Every source may also carry `identify_as` (`base.py:150`). Absent, it sends the project's
own User-Agent, which says what vedetta is (`DEFAULT_IDENTITY`, `base.py:60`); the
browser profiles are for a source that refuses that, and are decided case by case under
ADR-0019. The web interface's editor refuses, by name, a key nothing reads and a key the source's
adapter does not read, when the watchlist is saved (`configstore.py:234-259`, `486-514`).
A file edited by hand is **not** checked: `init` and `run` sync it as it is and drop a key
they do not know without a word (`config.py:160-163`). Check a hand-edited file before
using it:

```sh
python -c "from vedetta import configstore; configstore.validate('watchlist', open('TRIAL/config/watchlist.yaml', encoding='utf-8').read()); print('valid')"
```

### 2.2 The watchlist entry, and what `verified_on` means

The watchlist is `config/watchlist.yaml`; the shipped `config/watchlist.example.yaml` is
the model. An employer is a `key`, a `display_name` and a list of `sources`; a source is
`platform`, `identifier` and the keys above, and optionally `discovered_by`, `evidence`,
`verified_on`, `verified_note` and `enabled` (`configstore.py:181-191`). Invented
example:

```yaml
employers:
  - key: example-corp
    display_name: Example Corp
    sources:
      - platform: greenhouse
        identifier: examplecorp
        verified_on: 2026-12-08
        verified_note: "read 12 postings; titles match the employer"
```

**`verified_on` is the line between stored and polled.** A source without it is written
to the database and never polled; its employer is listed as not watched in the digest when it has no other enabled,
verified source (`config.py:114-119`, `run.py:52-66`, `run.py:69-85`, `cli.py:60-73`). It is a date on
which a human looked at real postings from the source and confirmed they belong to this
employer - not a formality, because identifiers can resolve to the wrong company. Set it
only after step 2.4 below, and say what you checked in `verified_note`. The Sources page
of the web interface has a Sample button that fetches a few live postings so a human can
read titles (`web/app.py:354-387`); it calls `fetch` outside `run.poll`, so the guard does
not apply to it (backlog D30), and it is no substitute for the trial below.

A source can also be added in the web interface: `/config/watchlist` is an editor for the
same file, which validates before it saves (`web/app.py:438-503`,
`configstore.py:51`). Either way the file is the single source of truth, and the database
is synced from it at the start of every `vedetta init` and `vedetta run`
(`cli.py:63`, `cli.py:104`).

### 2.3 The trial: one source, on a copy, recorded

The package must be installed first, as `AGENTS.md` says (`pip install -e ".[ui,dev]"`);
`python -c "import vedetta; print(vedetta.__file__)"` shows which checkout is being run.

`vedetta run` has no option to choose a source. It polls every enabled, verified source
in the database (`run.py:52-66`), and syncing a watchlist never removes a source from
the database (`config.py:114-189` only inserts and updates). So a shorter watchlist on a
copy of an existing database does **not** shorten the run. Two ways that do:

- **A new source: a fresh root.** Make an empty directory with `config/watchlist.yaml`
  holding only the new employer, and point the program at it; the database is created at
  `runtime/vedetta.db` under that root (`config.py:49-52`, `init` was run this way to
  check):

  ```sh
  vedetta --root TRIAL --config-dir TRIAL/config init
  vedetta --root TRIAL --config-dir TRIAL/config run --record DIR --stdout
  ```

  `DIR` must be outside `TRIAL` (the program refuses a directory inside its root,
  `cli.py:90-94`) and must be empty or new (`capture.py:307-340`). The first poll of a
  source is a seeding poll (below), which is exactly what a new source will be in
  production. Rules and profile fall back to the example files in the config directory,
  or to nothing if the directory has none; for a trial that only reads postings that is
  enough, but the labels in its digest are not the production ones.
- **An existing source, to repair or re-check: the copy of the database, the others
  switched off.** Copy the database (rule a), put a watchlist in the copy's config
  directory in which every other employer, or source, carries `enabled: false`
  (`config.py:114-189` writes `enabled` on every sync, and the poll query requires it,
  `run.py:62-63`), and run the same two commands with `--root` at the copy (`COPY`). The
  program opens the database named by `database` in the settings, relative to `--root`
  (`config.py:49-52`; `runtime/vedetta.db` when no settings file sets it). Put the copy at
  `COPY/runtime/vedetta.db`. If you copy a `settings.yaml` into the copy's config
  directory, check that its `database` is not an absolute path to the production file.
  `init` prints the path it opened on its first line (`database : ...`): read it before
  `run`.

Whatever you do, **do not `--record` a run of the whole watchlist unless you mean to**: it
is one real poll of every source, with the detail pages of the ones that read them.

**What a first poll does (seeding).** A source with no sighting on record is seeding
(`run.py:552-566`; a source whose earlier polls all failed is still seeding). Seeding
changes four things:

1. **No detail budget** (`run.py:209`). Normally a poll reads at most 150 new advert
   pages for the adapters that read one per posting; a seeding poll reads all of them,
   so a large SmartRecruiters, Workday or sitemap board is a long run of requests to
   someone else's server. Know the size first. It also means a first reading never
   defers an advert, so it is never SHORT for that reason (backlog D27).
2. **The postings are recorded and labelled but reported as seeded**, not as news
   (`run.py:680`); the digest says `SEEDED <n> existing postings from <m> newly watched
   source(s)` (`digest/render.py:145-155`), then how many of them pass your rules, and
   its subject says `<n> seeded (<w> workable)`, `(0 workable)` included. Those that
   pass are named once, in a block of their own after the NEW list and before
   EXCLUDED, `SEEDED AND WORKABLE (<w>)`: one line each, `- <employer> - <title> |
   <location> | published <date>`, best first with the order of the NEW list, at most
   40 lines. Past 40 the block counts the rest and points to the run's page in the
   interface, whose link "Postings this run saw first" lists every posting the run
   first saw, the excluded ones included. No later digest names these postings: they
   are not new any more.
   - **The same-run note.** A line of the block ending its title with `[also seen this
     run by an established source: possibly new]` is a seeded posting that a source not
     seeding on that run (one already watched) also sighted on the same run. Which of
     two sources creates a posting both list depends on the polling order (employer,
     then platform), so the new source may simply have reached it first: it may be
     genuinely new, and deserves a look like a NEW entry (backlog D46). The live digest
     and a rebuilt one (`vedetta digest --run N`) compute it the same way
     (`digest/rebuild.py`, `same_run_established`). If computing it fails during a run,
     the run and its digest go on without any note, and the run's progress notes say so.
3. **Nothing is sent when every source of the run seeded on it**: when each one's poll
   silently recorded at least one posting (decided after the polls, in `run._execute_in`;
   `digest/dispatch.py:47-49`); with `--stdout` the digest is only printed. A first poll
   that failed, or answered with nothing (`empty`, or SHORT with no item), has seeded
   nothing: that source stays seeding, so its first poll that answers is still recorded
   silently, and the run's digest is sent, with the failure under SOURCE HEALTH. The
   postings of the sources that did seed on it are still reported as seeded, not as news.
   The same holds for `vedetta run --seed`. That is the price of the rule: a run in
   which every source seeded mails nothing, so its SEEDED AND WORKABLE block reaches
   nobody. Its postings stay reachable later through the run's page in the interface
   ("Postings this run saw first"), and `vedetta digest --run N --stdout` prints the
   digest it would have been, block included, without sending it.
4. **Closures are unaffected**: `close_missing` runs as always, and on a first poll there
   is nothing on record to close. The guard's key-continuity rule (R3) has nothing to
   compare with and cannot fire (`boundary.py:225-226`); field drift (R4) needs five
   earlier postings (`boundary.py:84`, `drifted`).

**A source for an employer already watched** (a second route, or a move to another
platform) seeds the same way: seeding is decided per source, so its first poll records as
seeded everything it lists that is not matched to a posting already on record, and no
digest reports any of it as news, including what the employer published while its old
source was failing: the run's digest names only the workable ones, once, under SEEDED AND
WORKABLE (point 2 above), at most 40 of them, and nothing at all when every source of the
run seeded. On the one move on record nothing was matched: the two platforms wrote
locations differently. After that first run, read by hand what it recorded for the
employer. In the interface, the postings list filtered to the employer
(`/postings?employer=<key>`, with the employer's key in the watchlist, or click its name
on one of its postings) shows its open workable postings, newest first, each with its
publication date; "Everything" adds the excluded ones. Or with the agent interface's
reads (`docs/agent-interface.md`):

```sh
vedetta api v1 source <new source id>
vedetta api v1 source <old source id> --polls 200
vedetta api v1 postings --employer <key> --scope all --state all --limit 200 |
  python -c '
import json, sys
n = int(sys.argv[1])
d = json.load(sys.stdin)["data"]
print("next_before", d["next_before"])
for p in d["postings"]:
    if p["first_seen_run"] == n:
        kind = "workable" if p["workable"] else "excluded"
        print(p["id"], p["published_at"], kind, p["title"])
' N
```

The first gives the run of the new source's first poll, `N`; the second the old source's
polls, newest first, and so its last `ok`; the third prints the postings run `N` first
saw for that employer, with their publication dates; when it prints a `next_before` that
is not `None`, run it again with `--before` and that id. Those published after the old
source's last ok poll are what nobody read while it failed. Backlog D46 and D49 say why.

### 2.4 Read what was recorded

The capture is `DIR/run-<run>-source-<id>-<platform>.vedetta-capture.json`
(`capture.py:218-220`). Read its result without opening the postings' text:

```sh
python -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); r=d['result']; print(len(r['items']),'items;','incomplete' if r['incomplete'] else 'complete'); print(*r['notes'],sep='\n'); print(r['error']); print(d['guard'])" DIR/run-1-source-1-greenhouse.vedetta-capture.json
```

(`result` holds `items`, `notes`, `incomplete` and `error`, `capture.py:246-257`; `guard`
is the runner's refusal if there was one, `capture.py:291`.) Then replay it with the
runner's checks:

```sh
vedetta replay DIR --guard
```

Before trusting the source, check:

- **The keys are the platform's own stable ids**, not made of anything that changes: open
  a few `key` values in the capture and compare them with the platform's own identifier
  for a posting (a number, a UUID, a path). A key made from a title changes whenever the
  title does (`adding-an-adapter.md` section 6, rule 1).
- **No note about keyless records** (`... came without an 'id' ...`): that note means the
  platform returned records the adapter could not key, and the listing is marked
  incomplete.
- **The count is plausible against the site**: the number of items against what the
  careers page shows, counted by hand once.
- **`vedetta replay DIR --guard` reports the source as `identical` and the guard as
  `passes`**, with no refusal and no mark; `not evaluated` for field drift is expected,
  because a replay has no database (`cli.py:530-533`).
- **The second poll on the copy creates nothing.** Run it again, into a new directory
  (a directory that already holds a capture is refused, `capture.py:337-339`):
  `vedetta --root TRIAL --config-dir TRIAL/config run --record DIR2 --stdout`. The digest
  must carry no new postings for the source. An adapter that reads a detail page per
  posting must return re-sightings for the keys it knows (`adding-an-adapter.md` section
  4), and its second poll is the first with a detail budget of 150 (`run.py:209`).

If all of that holds, set `verified_on` in the production watchlist with a
`verified_note`, and let the scheduled run do the real first poll.

**What the digest shows the first days.** The first run: the `SEEDED` paragraph above
and, when the run is mailed and one of its seeded postings passes your rules, its SEEDED
AND WORKABLE block, and the source counted among the `ok` polls under SOURCE HEALTH (an
`ok` source is not named there) (`digest/render.py:173-191`). From the second
run its new postings are reported as news. Notes appear as `NOTE` lines under the
health section (`digest/render.py:245-249`); a recurring one is a decision for the
operator, not noise to ignore (the sitemap one, backlog D26, is the example). A source
with no `ok` and no SHORT poll for `SILENT_AFTER` = 10 runs in a row moves from FAILED
to SILENT (`run.py:99`); a SHORT day is an answer and restarts the count.

**The `walk:` line of an Eightfold poll.** Every Eightfold poll, failed ones included,
stores one more line at the end of its `source_poll.note`, after the note when there
is one: `walk: 75 listing pages read (26 before the restart, 49 after) in 93 s |
counts 400 x10, 388 x16 then 388 x49 | 0 retry waits, 0 s | 1 advert read in 1 s`. It
records how the walk went: the listing answers used (a page asked again after a retry
counts once), the `count` each one declared, in order, `N xK` meaning K answers in a
row declaring N, at most 8 runs per walk, then `... M more runs`, and walks split at a
restart. Then the waits before a retry, and the seconds spent in the listing and on
the adverts read after it, waits included. It is not a signal and it **never reaches
the email**: the digest, live or rebuilt, prints the note without it
(`adapters/base.py:622-635`). Only the dashboard and the agent interface show it,
the dashboard only for a poll that did not fail: its Detail column shows the error
when there is one, the stored note otherwise (`p.error or p.note`).

## 3. Reading a line, and repairing

The words are those of `digest/render.py` (the health section starts at `:173`); the
messages are those of the adapters (`adapters/*.py`) and of the guard (`boundary.py`).
"Recorded" means the poll's postings are kept; "closed" means `close_missing` retires
postings not seen this run: it skips an employer with any `error` or `partial` poll
(`run.py:530-537`), and that is the whole of what "nothing closed" means below.

| Line | What it means | Recorded / closed that day | Look first at | Fix path |
| --- | --- | --- | --- | --- |
| FAILED "board '...' not found (404) - the identifier is wrong, not the employer quiet" (Greenhouse, Ashby); "company '...' not found (404) - the identifier is wrong, ..." (SmartRecruiters); "endpoint not found (404) - the tenant or site name is wrong, ..." (Workday); "sitemap returned HTTP 404" (sitemap) | The identifier, endpoint or sitemap address resolves to nothing: wrong, moved, or the board is gone | Nothing recorded; nothing closed | The employer's careers page: does it still use this platform and this identifier? | Configuration only: correct `identifier` or `endpoint` in the watchlist, then section 2.3 |
| FAILED `HTTP 429`, with the note "1 request was refused with 429 and no Retry-After, so it was not asked again: ..."; or, when the answer carried the `cf-mitigated` header, FAILED `HTTP 429: a bot challenge (response header cf-mitigated: "challenge") - a refusal of this address or client, not a request to wait`, with the note "1 request was refused with 429 and no Retry-After, answered with a bot challenge (...) ..." | The platform refused the client: **not a shape change**. With `cf-mitigated` the CDN in front of it says so outright: it served a bot challenge, which is a refusal of the address or client and not a rate limit | Nothing recorded; nothing closed | Whether the refusal is per address (backlog D16, changelog 2026-12-07) | Not an adapter repair, and for a challenge nothing to change in code at all: it is the address the requests leave from. The poll is retried at the next run |
| FAILED `HTTP 5xx`, "transport: ConnectError" | The platform or the connection failed (adapters that retry did so first, `base.py:355-435`) | Nothing recorded; nothing closed | Whether it clears at the next run | Wait; if it persists it becomes SILENT after 10 runs |
| FAILED "response had no 'jobs' key" / "'jobs' list" (Greenhouse, Ashby), "no 'content' key" (SmartRecruiters), "no 'jobPostings' key" (Workday), "response was not JSON" | **The shape changed**: the answer is not the one the adapter reads | Nothing recorded; nothing closed | Section 3.1, step 1 | Section 3.1 |
| FAILED "all N postings came without an 'id' ..." (Greenhouse, Ashby), "... 'id' or a 'uuid' ..." (SmartRecruiters), "... 'externalPath', 'bulletFields' or a title ..." (Workday), each ending "the response has changed shape" | The field a key is made from was renamed or removed on every record | Nothing recorded; nothing closed | The capture: which field now carries the id | Section 3.1 |
| FAILED "N postings share K key(s) with a different title, location or url (for example '...')" (R1) | The key no longer identifies one opening, or the listing repeats a posting whose copies differ (a false alarm on Workday, backlog D21) | Nothing recorded; nothing closed | The capture's `guard` entry and the repeated key | If the platform's key changed meaning: section 3.1. If it is the repeated-posting false alarm it clears next poll |
| FAILED "N posting(s) came with an empty key" (R1) | Records came whose key is empty | Nothing recorded; nothing closed | As above | Section 3.1: the adapter must count such records, not emit them |
| FAILED "none of the N posting(s) returned can be placed" (R2) | Every item lacks a title or is a re-sighting of a key not on record | Nothing recorded; nothing closed | Titles missing in the capture | Section 3.1 |
| FAILED sitemap "N job pages matching job_url_pattern were read and not one gave a posting, ..." | Pages were read and none translated, and no posting already on record was listed: the site stopped serving what this source reads | Nothing recorded; nothing closed | The capture: status codes and markup of the pages | The pattern or the markup changed: `job_url_pattern`, or section 3.1 |
| FAILED sitemap "the sitemap returned N URLs but none matched job_url_pattern" | The pattern matches nothing | Nothing recorded; nothing closed | The pattern against real URLs in the capture | Configuration only |
| No digest; the mail "Vedetta run failed" ends "stopped: the run lock taken by ... was lost - ..." and "run N's new postings are in no email ..." (exit 4) | The run sent no request for 30 minutes, another run judged it dead and took the lock over, and this one stopped at its next request. `relabel`, `backfill-text --apply` and `reread-text --apply` stop the same way, exit 4, and keep nothing | The polls it finished are recorded; nothing closed; the run is marked failed; no digest | Which run holds the lock now (`run.lock` beside the database), and why this one stalled | Its new postings are in no email, and the next run re-sights them, so they are not new to it either: queue them with `vedetta digest --run N`, N from the mail's last line (`vedetta digest --list` shows finished runs only, not this one) - it is queued for the host transport and goes out with the next scheduled run, to the usual recipient, marked as rebuilt and with closures shown as 0 |
| SHORT with "N posting(s) came without an 'id' ... and not recorded" (and the Workday and SmartRecruiters variants) | A few records have no key and were left out and counted; the rest are fine | The others recorded; **nothing closed for this employer** | Which records and whether it recurs; a record served on every poll keeps the employer SHORT (backlog D25) | If it recurs: the adapter's keying (section 3.1) or accept it knowingly |
| SHORT with "none of the N keys this poll returned is among the M this source has on record" (R3) | Every key is new: see below | Postings recorded; **nothing closed for this employer that day**; clears by itself next poll (the keys are now known) | Below | Usually nothing |
| SHORT with "listing was N short of its declared M postings - ... nothing is closed from this poll", or "stopped at this adapter's own page cap of ..." (Workday), or "stopped at this adapter's own cap of N listing requests ..." (Eightfold) | The board served fewer postings than it declares, within a small tolerance (a board changing while it is read), or more than the adapter's page cap. Also when that leaves **0 postings**: such a poll is SHORT, not EMPTY, because the adapter calls the listing incomplete | The postings served recorded; **nothing closed for this employer**, even beside a sibling route that answered `ok` | Whether it recurs | A one-off: nothing. Every day: the page cap (raise `MAX_PAGES`) or a board that no longer serves what it declares (section 3.1) |
| SHORT with "the listing held postings past the N the board declares, so the walk may have stopped before its end; nothing is closed from this poll" (Eightfold) | A full page of the listing reached past every `count` the board declared: it holds more than it says, and the walk, which stops by the count, may have missed the rest | The postings served recorded; **nothing closed for this employer** | Whether it recurs; the capture's `count` against the postings served | A one-off: nothing. Every day: a board whose count no longer means its size (section 3.1) |
| SHORT with "the top of the board's fullest view (N postings) could not be read in full, and M posting(s) on record were not seen; the newest may be among them, so nothing is closed from this poll" (Eightfold) | Some answer carried a larger `count` than every answer read at start 0, and eight more asks of the top never met it (or the counts differ by more than a page), with an open posting on record unseen. The board's answers lag minutes behind its changes, so either a current answer holds new postings at its top that the walk never read, or a stale answer still held postings just taken down - then those are the open postings unseen, nothing was missed, and only closures are delayed, until the next whole poll | The postings served recorded; **nothing closed for this employer** | Whether it recurs; the capture's `count` of each answer at start 0, and which answers carried the larger one | A one-off: nothing. Often: backlog D31 |
| SHORT with "N listing page(s) could not be linked to what was already read, the first at start S: a posting may have been missed between them, so nothing is closed from this poll" (Eightfold) | A page of the listing began with a posting the walk had not read, and stepping back did not find one it had: the board's answers came from copies of the list (a stale one and the current one) that differ by more than about twenty postings above the read point, or the list moved more than that behind it | The postings served recorded; **nothing closed for this employer** | Whether it recurs, and the capture: the `count` of each listing answer shows how far apart the views were | A one-off: nothing. Every day: the views are further apart than the step back reaches (`BACK_OFF`, `MAX_BACK_OFFS`; backlog D31) |
| SHORT with "N id(s) came twice in the listing with a different title, place or address (...); the first was kept and nothing is closed from this poll" (Eightfold) | One id served twice with different content: either a posting edited during the walk or an id that no longer names one opening (what R1 refuses) | The first copy recorded; **nothing closed for this employer** | The capture: the two copies of the id | A one-off: nothing. Every day: section 3.1, the key may have changed meaning |
| SHORT with "N adverts were not read and not recorded on this poll: the detail budget of 150 was spent. Nothing of this employer was closed on this poll; a later poll reads them: ..." | More new postings than the detail budget of 150 (Workday, SmartRecruiters, sitemap): the rest were left for later polls, never recorded from the listing alone (`base.py:268-293`, backlog D27). Never on a first poll, which has no budget | The postings read are recorded; **nothing closed for this employer** while any advert is left; it clears by itself the day the backlog is read (about one day per 150) | The count in the note: falling each day is a backlog draining - a board after a change of keys, or a burst of new postings. **The same count every day on a sitemap source** means `job_url_pattern` matches more than 150 pages that never become postings (they are read, spend the budget and are asked again every poll, backlog D26): the source stays SHORT and closes nothing until repaired | A draining backlog: nothing. A constant count on a sitemap source: narrow `job_url_pattern` (configuration only, section 2.3) |
| NOTE "N job pages matched job_url_pattern but were not recorded - ... - and are asked again next poll" (sitemap) | Matched pages that gave no posting; the poll is still `ok` | Recorded; closes as usual | The counts per cause in the note: 410 and 404 are closed adverts, a markup count is a possible redesign | Nothing, unless the markup count grows: then section 3.1. The open question and the cost are backlog D26 |
| NOTE "... came without a location / a url / a publication date / an advert body, though each of the last 5 postings first recorded from this source had it" (R4) | The platform may have stopped sending or moved the field | Recorded; closes as usual | The capture of that poll: is the field missing, or renamed | Section 3.1 for a field; nothing for a one-off |
| NOTE "field drift (R4) not evaluated: reading this source's history failed (...)" | The history query could not read the database | Recorded as it came | The database | Not an adapter matter |
| EMPTY "a board with no postings, or a wrong identifier" | The platform answered, with no postings, and the adapter did not call the listing incomplete (one that did is SHORT with 0 postings and the adapter's note, and closes nothing) | An empty poll is not an error: **an employer with another source that answered `ok` has its postings closed** (`run.py:530-537`) | Is the board really empty? Compare with the site | If it is wrong: the identifier |
| SILENT "no ok or short poll for N runs in a row" | The last 10 polls hold no `ok` and no `partial` (SHORT) - errors, or empty boards (`run.py:99`, backlog D16 as changed by D27); the line prints the last reason | As the last reason | The last reason it prints | The row of that reason |
| (nothing: fewer or poorer postings than the site shows) | A change the guard cannot see: a value's format, a key whose meaning changed, an advert body that is never missing from the text (SmartRecruiters, backlog D28) | Recorded | A manual comparison with the site, and the capture | Section 4, then 3.1 |

**Under a SILENT entry**, after its own lines, a count and what switching the source off
does. The count, left out at zero, is of the employer's open postings no run has seen
for `SILENT_AFTER` runs or more, and how many of them are workable (`run.silent_stakes`;
the counts are the employer's, so two silent sources of one employer show the same).
Then the lever: `enabled: false` on that source in the watchlist file, and what it does,
said for each entry. With no other enabled, verified source and the no-route rule at
work, the employer has no route to poll once it is off, so it is listed under TO BE
ENDED and its postings are ended after `noroute.WAIT_DAYS` run days; until then they
stay open and counted. With no other source and `no_route.enabled: false`, nothing is
listed and the postings stay open. With another enabled, verified source (it may be
silent too) the employer is not listed under TO BE ENDED, but the polls of its
remaining sources can close the postings they do not list, as every complete poll does.
An enabled source that is not verified is not another source here: with only that one
left, switching the silent one off lists the employer at once.
The dashboard's Silent table shows the counts in a column that links to those postings;
the lever is not on the dashboard.

**R3, "none of the N keys ... on record".** The guard fires when a source has keys on
record, the poll returns at least two distinct keys and none is on record
(`boundary.py:123`, `:201-238`). Three things cause it; look at them in this order:
(1) **the endpoint or identifier was changed** in the watchlist, so this is a different
board and every key is new; (2) **the platform changed its ids**; (3) **a small board
turned over completely in one day**. In none of them is the adapter wrong, as long as the
new keys are the platform's own. The poll is recorded and `partial` once. On a board
larger than the detail budget of 150 the postings not yet read are deferred, so the
following polls are SHORT with the deferral note and close nothing until every advert
has been read; then the poll is `ok` and only what really went is closed (backlog D27).

### 3.1 The repair procedure

For a shape change (the rows that say "section 3.1"):

1. **Reproduce on a copy.** Copy the database (rule a), switch the other sources off
   (section 2.3), and run `vedetta --root COPY --config-dir COPY/config run --record NEW
   --stdout`. The failed poll is recorded too: its capture holds the adapter's own error.
   Do this before changing anything: this capture is what proves the repair, and the old
   one is what proves you broke nothing (step 5).
2. **Read the new shape** in `NEW/run-<run>-source-<id>-<platform>.vedetta-capture.json`:
   the recorded response bodies are stored base64-encoded (`capture.py:109-110`), and the
   guard entry says if the runner refused the adapter's output.
3. **Fix the adapter**, and only its `fetch` loop where the platform's field changed. The
   rules it must keep are `adding-an-adapter.md` section 6; the example of this repair, with
   its expected output, is section 9 of that file. The invariant of section 4 below is not
   negotiable.
4. **Prove it on the failed capture.** On a platform answered in one request (Greenhouse,
   Ashby), `vedetta replay NEW --guard` shows the repaired source as `differs` - the
   capture holds the failure, and the difference is the repair - with the guard line
   `passes`, and the items are the ones you expect. On a platform that reads a detail page
   per new posting (SmartRecruiters, Workday, the sitemap), the failed poll stopped before
   any detail page was asked, so a posting not yet on record makes the repaired source
   `not replayable`, naming the request that was never recorded; the proof is then a
   second `vedetta run --record NEW2 --stdout` on a fresh copy, with the fix in place,
   read as in section 2.4. Every other source must stay `identical` (or `identical except
   fields not comparable` for Workday on a day other than the capture's, `capture.py:504-521`).
5. **Prove you broke nothing.** `vedetta replay OLD --guard` on a capture of the same
   adapter kept **from before** the change: every source `identical`. This is the step
   captures are kept for. For Workday the status is `identical except fields not
   comparable`, since OLD is from another day, and the exit status is then 1 all the same;
   read its lines rather than the exit code.
6. **Tests.** Add a fixture test for the new shape, written by hand and anonymised
   (`adding-an-adapter.md` section 11), and run the full suite. Each new test is shown red
   by a mutation (rule c).
7. **Review and release.** A reviewer who did not write it repeats mutations. A human
   commits and deploys; the first scheduled poll afterwards is checked in the digest.

**Deploying the run-lock change (changelog 2026-12-09).** Deploy the run-lock change to
both containers while no run is in progress, and start none until both are up: the
version before judges a lock by its start and deletes any lock when it ends, so a mixed
pair can run two runs at once or stop a long run.

**A command run by hand in the interface's container** needs `--root /data --config-dir
/data/config`, as in `vedetta --root /data --config-dir /data/config digest --list`. The
image's entry point gives them to `vedetta` (`Dockerfile:25`), but that container runs
`vedetta-web`, and `vedetta` does not read the environment the interface reads: without
`--root` it takes the working directory, where there is no database, and on 2026-12-24
`vedetta digest --list` failed there on the read-only file system, writing nothing
(backlog D47).

For a source that only needs configuration (404, a pattern), the cycle is: edit the
watchlist, section 2.3, section 2.4.

### 3.2 Switching off a route: the no-route rule

The code described here was built on 2026-12-25. It is not deployed and has not run on
the production database; until it is deployed, switching a source off ends nothing. Source of every statement below:
`vedetta/noroute.py`, `vedetta/run.py`, `vedetta/digest/render.py`,
`vedetta/digest/rebuild.py`, `vedetta/web/templates/dashboard.html`,
`vedetta/configstore.py` and ADR-0022.

**What switching off an employer's last route now starts.** An employer that is enabled
but has no enabled, verified source is polled by nobody, so nothing would ever close its
postings. Each scheduled run now lists that employer in TO BE ENDED in its digest (and
under "To be ended (no route)" on the dashboard), with its open postings, its last poll
and "listed on N run days of 28" ("1 run day" the first time). The count is of the distinct
UTC dates of finished scheduled runs, since the employer's last poll, that listed it in
TO BE ENDED (a run that does not mail its digest, a run with the rule switched off and a
run whose rule failed write no notice and add no date); two scheduled runs on one date
count once. After 28 run days of notice its open postings are ended in a scheduled run
that mails its digest: the digest shows them under ENDED, NOT CLOSED, and the postings
page shows "Ended: no route", never "Closed". Nothing is deleted. A poll of any of its sources, manual or
scheduled, moves the last poll and starts the count again. So a route under repair is
safe for a while, but the clock starts the day you switch it off.

**What stops or undoes it.**

- Give the employer an enabled, verified source again. At the start of the next run, before
  any poll, the restore step reopens every posting the rule still holds for it (RESTORED
  in the digest); the ordinary rule of section 3 then closes, in the same run, whatever
  the source no longer lists, and the digest says how many of the restored postings that
  poll closed again.
- Or set `no_route.enabled: false` in `settings.yaml` (the example is
  `config/settings.example.yaml`); a bare `no_route: false` does the same. Nothing is
  ended, the count is paused, and the next run restores everything the rule still holds
  ended, for every employer. Set it back to `true` (or remove the key) and the count
  resumes; an employer whose count had already reached 28 is ended at the next scheduled
  run that mails its digest, with no new notice period (ADR-0022).

**A switch the rule cannot read.** The rule reads `true` or `false`, bare or under
`enabled`; a missing or empty `no_route`, or a mapping without `enabled`, reads as on.
For any other value the rule raises one of two messages: `'no_route' must be a mapping,
or true or false`, or `'no_route.enabled' must be true or false`. Every run then reports
the rule failed at the restore step (NO-ROUTE RULE FAILED), nothing is ended and nothing
is restored, and the dashboard says the rule cannot run, until the settings are
corrected. The configuration store refuses to save such a value in the first place.

**The batch table.** The dashboard table of ended batches lists the 50 most recent.

**The limit.** A run never ends more than 750 postings. If the open postings of the
employers due in one run are more than that, nothing is ended and the digest says HELD
with the figure and the employers due. A watchlist that lost its `verified_on` values
looks exactly like this: check that before anything else.

**A disabled employer is out of the rule.** The rule applies to an employer with
`enabled: true` only. If you switch off the employer as a whole, its open postings stay
open, as before.

**NO-ROUTE RULE FAILED.** This block means the rule's own code raised an error. The run
itself finished: every source was polled and the digest was built as usual. The block
names the step that failed, `restore` (before the polls) or `end` (after them), and the
error. Nothing half done is kept: the failed step is rolled back, so it ended or
restored nothing; a restore that had completed before an `end` failure stays and is
listed under RESTORED. The next run tries again; if the block comes back, the error text
is what to report.

Three small facts:

- A missing date in these blocks prints as `never`. For a last poll it means none of the
  employer's sources was ever polled; for a last sighting, see the rebuilt digest below.
- A rebuilt digest (`vedetta digest --run N`) reads the rule's blocks back from what run N
  recorded, without the total of postings without a route that a live digest can carry in
  its subject and without a failure block, and lists TO BE ENDED only for the scheduled
  runs that wrote notices (those that ended the due employers, if there were any, and
  those that held). The triage states shown in a rebuilt "ENDED, NOT CLOSED" block are
  read as they stand when the digest is rebuilt, not as they stood in run N. There the
  last-seen date of an employer is the latest run, no later than the ending run, that
  saw one of its ended postings, and it reads "never" only when none of those postings
  has a sighting recorded up to the ending run and all of them were seen again after it.
- Manual and web runs restore but never end and never count a day.

### 3.3 The digest as it was composed

Every digest text that `dispatch` composes is kept in the database, table `digest_text`
(`vedetta/db.py`, `vedetta/digest/dispatch.py`): its subject and body byte for byte, what
was done with it (`skipped`, `queued`, `sent` or `unsendable`), whether it was rebuilt,
when it was composed and when its delivery was recorded. That covers the scheduled run,
a run started from the interface, and `vedetta digest --run N`. A rebuilt digest keeps a
second row beside the first, for the same run.

- **When the row is written.** After the delivery step, never before it: after the
  outbox file is written (host transport, or mail not configured), after the SMTP send
  returns, and for a skipped digest at once. A row never says a digest was queued or
  sent when it was not. If the write fails, the digest is still queued or sent as
  before, and the outcome's message ends "The text could not be kept."
- **When it counts as delivered.** On SMTP, as soon as the send has returned and the
  run is recorded as sent. On the host transport, when the runner calls
  `vedetta outbox --sent N`: that stamps the latest text of run N that was queued
  (`queued` or `unsendable`), never a skipped or a sent one. If stamping fails, the
  delivery is still recorded and the queued file still removed: the command prints
  "the delivery time could not be kept: ..." on stderr and still exits 0, so the runner
  does not mail the digest again.
  The scheduled runner discards that stderr (`run-vedetta.sh`), so on the host transport
  a missing delivery time is seen only as a `sent_at` left empty.
- **Printing it.** `vedetta digest --run N --as-sent` prints the kept subject and body,
  in the layout of `--stdout`, and one line on stderr: the action, when it was composed,
  when it was delivered or "no delivery recorded", and how many texts are kept for the
  run. It shows the latest text that was not skipped, or the latest skipped one when
  there is no other. It reads only: it rebuilds, queues and sends nothing, and it
  cannot be combined with `--stdout`. With nothing kept it says "no digest text is kept
  for run N" and exits 1, which is the answer for every run older than the table.
- **On the run page.** `/runs/N` has a collapsed "The digest as composed" showing the
  same text, when one is kept.
- **What keeps nothing.** `vedetta run --stdout` and `vedetta digest --run N --stdout`
  only print a digest; they do not go through `dispatch`, so no text is kept for them.

### 3.4 STILL POLLED, NOT IN THE WATCHLIST FILE

Deleting an employer or a source from the watchlist file does not stop it: the sync only
inserts and updates (`vedetta/config.py`, `sync_watchlist`), so the row stays enabled and
verified, and every run polls it (`vedetta/run.py`, `verified_sources`). Each run names
such rows, before it polls (`run.unlisted`, ADR-0024):

- in the digest, after NOT WATCHED, under "STILL POLLED, NOT IN THE WATCHLIST FILE
  (read: <file>)", one line per source: "the employer is not in the file", or "this
  source is not in the file, the employer is";
- in the subject, "N polled, not in watchlist file", N counting sources;
- on the dashboard, in a table of its own after "Not watched", and on the Sources page
  as a "not in the watchlist file" tag on the row;
- in NOT WATCHED and in the dashboard's Not watched table, as ", not in the watchlist
  file" after the gap of an employer whose key the file does not mention.

Nothing is switched off. What to do:

- **You meant to stop it.** Put the entry back with `enabled: false` on the employer or
  on the source. The next sync writes it, the row is no longer polled, and it leaves the
  list. An entry with `enabled: false` is in the file.
- **You did not mean to delete it.** Put the entry back as it was.
- **Every row is listed.** The file read is empty, truncated, or not the one you think:
  read the file name in the heading. `watchlist.example.yaml` there means there is no
  `watchlist.yaml` in the configuration directory, and the example's employers have
  been added to the database by the sync (backlog D50).

The comparison is on the employer key, the platform and the identifier as the sync
stores them: a platform whose case changed, or a source moved under another employer,
is a new row to the sync, and the old one stays polled and listed. A rebuilt digest
carries no such list.

### 3.5 A rule that reads a figure: label first, exclude later

A rule with an `extract` reads figures from the advert and labels the posting when the
largest of them, at or under its `ignore_above`, passes its `compare`; the example is
`seniority-far-above` in `config/rules.example.yaml`. Its label excludes nothing until
its id is listed under `exclude_if` in profile.yaml (`profile.blocked_by`). Adding such
a rule in two moves lets you read every posting the second move will fold before it
folds them.

- **The Check reads titles only.** The Check of rules.yaml matches a new or
  changed rule against the titles of the open postings only (`predict.rules_effect`): it
  never reads the advert's text, so a figure written there is not seen. The Check of
  profile.yaml compares location verdicts only (`predict.profile_effect`) and does not
  read `exclude_if`, so adding the id there shows nothing that would stop being
  workable.
- **Label first.** Add the rule to rules.yaml with its id left out of `exclude_if`, then
  relabel (`vedetta relabel`, or Re-apply Rules on the Postings page). A label whose id
  is not under `exclude_if` changes no posting's side unless its `kind` is `cluster` (a
  cluster label can lift `no-target-track`). So for any other kind the relabel's moved
  counts ("moved" on the command line, "Changed side" in the interface's message) are 0
  and 0; whatever they count was moved by something else, such as another edit or
  verdicts older than the configuration. A posting without a stored text is never given
  the label of a rule that reads the body, as this one does (`field: body`): on these,
  relabel judges only the profile and the `field: title` rules (`run.relabel`, point 2).
- **Read the postings that carry it.** On the Postings page, choose the rule's label in
  the Labels filter (or put `label=<rule id>` in the address: the filter lists the most
  frequent labels first), with Everything as the scope and Open and closed as the state.
  The count beside the label is then how many postings carry it; with Workable as the
  scope it is how many the next move will fold when nothing else changes. The page
  shows at most 200 of them, newest first ("capped at 200" above the list when there
  are more), so past 200 the count is the only full figure. Save View keeps the
  filter, not the list: opened later, it shows whatever carries the label then, with
  the same cap.
- **Exclude later.** Add the id to `exclude_if` and relabel again. The first moved count
  is how many postings went from workable to excluded, closed ones included. When
  nothing else changed, it is the label's count less the postings another reason
  already excluded. A view saved with Everything as the scope still shows the label's
  postings, the folded ones included, at most 200 of them; with the default scope,
  Workable, the folded ones no longer show.
- **Which digest lists them.** A digest's EXCLUDED BY YOUR PROFILE block holds only
  postings its run saw first (`posting.first_seen_run`), and none the run recorded as
  seeded. The second move folds postings already stored. The digests already sent do not
  change, and no later run sees those postings first, so no later run's digest lists
  them in that block: read them as in "Read the postings that carry it" above, with
  Workable as the scope, before the second move. A digest rebuilt afterwards (`vedetta
  digest --run N --stdout`) reads the verdicts as they stand now, so its block counts
  the folded postings that run N saw first and did not record as seeded, and names them
  up to its caps. Within that block a digest names first, under "Excluded only by a
  figure read from the advert", up to 40 postings, each with the figure and, when it has
  one, the link: those with at least one blocking label (a label whose `explain` is one
  of the posting's reasons), every blocking label made by a rule and carrying a value,
  and every reason carried by one of them. A rebuilt digest does not put under that
  heading a rule whose `explain` contains `; `: it splits the stored reasons there.

## 4. The invariant: a key already recorded stays byte-identical

`reconcile` matches a posting on `(source, platform_key)` first (`run.py:346-355`). A key
that changes by a character no longer finds its posting by that first rule. The posting is
then matched by its normalised title and location (`reconcile`'s second rule,
`run.py:375-386`) if both are unchanged; otherwise it is created again and reported as
news, and the old record, no longer seen, is closed. On an adapter that reads a detail page
per new posting, every changed key is also a detail read against the budget of 150, so on a
larger board the rest is deferred and the source is SHORT, closing nothing, until all
are read (backlog D27). Only a test that
pins a key's exact value notices it, as `test_workday_keys_recorded_before_are_byte_identical`
does; nothing else sees both forms at once. So every repair must show that the key function maps every input it
used to map to the same output; only inputs that previously produced no usable key may
change (as the Workday keyless rule did: every key that could exist before is
byte-identical, only the cases that were `"None"` or skipped became counted).

How to show it:

- **Replay old captures**: `vedetta replay OLD --guard` is `identical` on every capture of
  the adapter kept from before (step 5). `identical` compares every field of every item, keys and content hashes included,
  and the notes, the incomplete flag and the error (`capture.py:223-235`, `370-411`).
- **Cross-check old and new key functions.** Write the old expression and the new
  function side by side in a scratch script and run both over every combination of the
  inputs they read (each field absent, null, empty, whitespace, present); they must
  differ only on the inputs you meant to change. The Workday change was checked over 540
  combinations of three fields.
- **Count key forms on a read-only copy.** Before changing a key function, find which
  forms exist in production data, so that a fallback never used is not rewritten for
  nothing, and one that is used is not broken:

  ```sh
  python -c "import sqlite3; c = sqlite3.connect('file:COPY.db?mode=ro', uri=True); print(c.execute(\"SELECT s.platform, s.identifier, count(DISTINCT sg.platform_key), min(length(sg.platform_key)), max(length(sg.platform_key)) FROM sighting sg JOIN source s ON s.id = sg.source_id GROUP BY s.id\").fetchall())"
  ```

  and, for a key made of a fallback, a count of the keys that are not the primary form
  (`WHERE sg.platform_key NOT LIKE '/%'` for a path-keyed platform, for example). A count of
  zero means the fallback has never been used.

**When the platform itself changed its ids.** Then the old keys are gone from the
platform and nothing can map them. The guard marks the day (R3, section 3); the adapter
is not wrong if the new ids are the platform's own, and there is nothing to repair.
Postings whose title and location are unchanged are matched to their earlier record by
`reconcile`'s second rule; the rest are created again (`boundary.py:213-223` states the
consequences for a board larger than the detail budget).

## 5. Adding a platform

1. Read `adding-an-adapter.md`: sections 1 to 5 for the class and the registry line, 6 for
   the contract, 11 for the fixtures.
2. The order that held: **the contract test entries first** (`EMPTY_LISTING` and the keyless
   case in `tests/test_adapter_contract.py`, the `COUNTED` table in `tests/test_identity.py`,
   section 10 of `adding-an-adapter.md`), then **the adapter against a capture** of one request to a
   demo board (section 8), then **the guard's verdicts** with `vedetta replay DIR --guard`,
   then **one real run on a copy** of the data with only that source (section 2.3 here).
3. Register it in `vedetta/adapters/__init__.py` and nowhere else; then the checklist
   below.

## 6. Before proposing a merge

- [ ] The full suite is green, with the counts written in the changelog.
- [ ] Every new test has its mutation, shown red for the right reason and restored.
- [ ] Replay of every existing capture: `identical`, except what the change intends.
- [ ] `vedetta replay DIR --guard`: the guard refuses and marks nothing unintended.
- [ ] No key on record changed (section 4).
- [ ] No employer name, address, host, port, posting title or capture in the diff.
- [ ] The changelog says "built, not deployed" (or what was deployed, and when).
- [ ] Reviewed by someone who did not write it, who repeated some mutations.
