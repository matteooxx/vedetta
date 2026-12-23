# Adding an adapter

**Date:** 2026-11-13, revised 2026-12-08. **Question this answers:** what do I do,
exactly, to add a hiring platform?

Every behaviour below carries the `file:line` where it can be read, as of 2026-12-08 at
`c3482da` (1014 tests passing, 4 skipped, 4 xfailed). Every reference in this file was
re-read against that commit on 2026-12-08, including those the earlier edits had left
stale. If a line number has drifted, the behaviour is what to check, not the number.

An adapter speaks to one *platform*, not to one employer (`vedetta/adapters/base.py:3-4`).
It returns what the platform said plus a stable key, and never decides whether a posting
is interesting (`base.py:6-7`).

To add an employer on a platform that already has an adapter, or to repair a source that
broke, follow the procedure in [`sources-runbook.md`](sources-runbook.md); this file is
about writing the adapter itself.

## 1. The file and the class

Create `vedetta/adapters/<platform>.py`. Copy the nearest existing one:
`greenhouse.py` when one request returns everything, `smartrecruiters.py` when each
posting needs a second request for its text.

- Subclass `Adapter` (`base.py:140`) and set `platform` to the exact string the watchlist
  uses (`greenhouse.py:21-22`). The runner looks the adapter up by that string
  (`run.py:186`, `config.py:160`).
- The class is built with **no arguments** (`run.py:203`).
- `fetch` has this signature (`base.py:451-453`), and the runner passes all four
  (`run.py:227-232`), after setting `adapter.open_keys`, the known keys still open (`base.py:155-162`):

  ```python
  def fetch(self, source: dict, known_keys: set[str] | None = None,
            detail_budget: int | None = None, progress=None) -> list[RawPosting]:
  ```

  `source` carries `identifier` and `endpoint` (`greenhouse.py:31-32`) plus the declared
  parameters (section 3).
- **The first statement of `fetch` is `self.identify(source)`** (ADR-0019), and every
  request goes through `with self.client() as client:`, never a bare `httpx.Client`.
  `identify` chooses the profile the source names in `identify_as` (the default when it
  names none, an `AdapterError` for a name that is not a profile); `client()` sets that
  profile's User-Agent and writes the note that records it. Without the call `client()`
  raises, so the poll fails loudly rather than sending as anybody.
- Return one `RawPosting` per opening (`base.py:110-121`): a stable `platform_key`, `title`,
  `location`, `url`, `published_at`, `text`, `raw`, `resighting`.
- To fail, raise `AdapterError(message, http_status=...)` (`base.py:132-137`,
  `greenhouse.py:43-47`). It is recorded as an `error` poll (`run.py:242-272`); any other
  exception is recorded too (`run.py:273-283`).
- To say something that went oddly without going wrong, `self.note(...)`
  (`base.py:295-304`). `incomplete=True` additionally says the listing may be short: the
  poll is recorded `partial` (`run.py:297`) - even with no items, as it is read before
  `empty` - and `close_missing` closes nothing for that
  employer (`run.py:530-537`).

## 2. The registry line: the only place

In `vedetta/adapters/__init__.py` add one import and one entry
(`__init__.py:12-16`, `18-24`):

```python
from .myplatform import MyPlatformAdapter
...
    MyPlatformAdapter.platform: MyPlatformAdapter,
```

Nothing else is edited. The docstring says it (`__init__.py:3-4`) and the readers confirm
it: the runner (`run.py:186`), the watchlist validator (`configstore.py:130-132`,
`configstore.py:190`, `configstore.py:501`) and the watchlist sync (`config.py:121`,
`config.py:160`) all read
that one dictionary. **Never copy or rebuild it** (`__init__.py:6-10`); a test fails if
`run.ADAPTERS` or `configstore.ADAPTERS` stops being the same object
(`test_run_uses_the_registry_itself_not_a_copy` in `tests/test_adapter_contract.py`).

## 3. `params`: the extra source keys you read

If `fetch` reads a key from `source` beyond the generic ones (`platform`, `identifier`,
`endpoint`, the verification fields), declare it **added to the base's set**:
`params = Adapter.params | frozenset({"my_key"})` (example: `SitemapAdapter.params` in
`sitemap.py`). The base declares `identify_as`, which every adapter reads through
`identify`; a `params` that replaced it instead of adding to it would make the
watchlist refuse `identify_as` on your platform as a key your adapter never reads. An
adapter with no keys of its own declares nothing and inherits the base's.

If you do not declare it:

- the watchlist refuses the key on save. A key no adapter declares is an unknown key
  (`configstore.py:234-259`); a key some *other* adapter declares is refused on your
  platform by name (`configstore.py:462`, `486-514`, test `tests/test_configstore.py:120-130`);
- and it would not reach `fetch` anyway: sync stores only the declared parameters
  (`config.py:161-163`), as JSON in `source.params` (`db.py:46-49`), and `source_dict`
  spreads them back (`db.py:381-399`). `job_url_pattern` and `job_url_exclude` are the two
  declared parameters that have a column of their own (`config.py:124-126`).

Declared parameters are also covered by `tests/test_source_params.py:64-76` and `:235-236`,
which read `ADAPTERS`, so yours is followed through insert, update and removal without
editing that file.

## 4. `resighting`: when to set it

Only for a key that is in `known_keys`, when you are *not* re-reading its page: emit
`RawPosting(platform_key=key, title="", url=url, resighting=True)`
(`base.py:464-469`; `smartrecruiters.py:61-63`, `sitemap.py:120-121`,
`workday.py:102-104`). The runner then keeps the posting open, creates nothing, and carries
the previous content hash forward (`run.py:346-355`, `run.py:425-435`).

If you do not set it:

- an item with an empty title is **not** taken for a re-sighting. It is dropped, with a
  note on the poll (`run.py:366-370`, `run.py:698-713`, `754-773`);
- a posting you simply do not emit is not seen this run, and `close_missing` closes
  postings whose `last_seen_run` is older, for an employer whose polls were healthy
  (`run.py:542-549`). That is why the flag exists;
- `resighting=True` on a key with no record is dropped too, with a different note that
  calls it an adapter fault (`run.py:360-364`, `run.py:770-772`).

Both notes land on `source_poll.note` and in the report (`run.py:704-711`), and the digest
prints them (`digest/render.py:245-249`).

## 5. `text`: leaving it empty is a choice

`text` is what the body rules and the skill matcher read (`base.py:476-478`). Leave it
empty and **they read the title instead**: `run.py:666-667` substitutes the title and
labels the stored row `title-fallback`; the engine's `body` is then that title
(`labels/engine.py:123-126`). Rules scoped `field: title` are unaffected.

That is acceptable when the platform really has no advert text, and wrong when it has one
you did not fetch. The five existing adapters all fill it with title, location and body
(`greenhouse.py:83`, `workday.py:293`, `smartrecruiters.py:170`, `sitemap.py:344`,
`ashby.py:112-114`); do the same when you can.

What you put in `text` at first sight is **kept whole** in `posting_text`
(`run.py:670-672`) and is what every later `relabel` judges again (`run.py:799-800`, `890`).
It is written only for a posting's first sight (`run.py:666-672`, inside `if is_new`), so a title-only text
stays title-only. `raw` is stored JSON-serialised and whole (the `INSERT INTO posting`
in `reconcile`; an older run cut it); `relabel` no longer reads it, and `backfill-text`
rebuilds Greenhouse only (the opening docstring of `vedetta/backfill.py`, and the
loop in `backfill` that counts each posting as `with_text`, `without_text` or
`unreadable`).

Past the detail budget a new posting is **deferred** with `self.deferred(url, detail_budget)`
(`base.py:268`, `485-486`), never emitted from the listing alone. `deferred` sets
`incomplete`, so the poll is `partial` (SHORT) and nothing of that employer closes until
the backlog is read (backlog D27). A seeding poll has no budget (`run.py:209`) and never
defers.

## 6. The contract, in five rules

These are the five things an adapter promises and that the code now checks or enforces.
The first two are enforced at runtime by the runner's guard (next section); the third
and fifth by tests that run over `ADAPTERS`; the fourth by the adapters' own code, in
all six of them (Greenhouse, SmartRecruiters, Ashby, Eightfold and Workday count keyless records,
the sitemap adapter counts unread pages), and by a contract test for four of them
(Greenhouse, SmartRecruiters, Eightfold and Workday). Rules 3 and 4 are also worded in the
docstring of `Adapter.fetch` (`base.py:451`).

1. **Each opening has one non-empty `platform_key`, and two items with the same key are
   the same opening.** Enforced by R1 (`boundary.py:154-178`). Exact duplicates are
   tolerated, because a listing that repeats a posting across pages is a platform fact
   and merging the copies is right; keys are compared as text, as the database compares
   them (`boundary.py:166-170`).
2. **A poll that returns items returns at least one the runner can place.** Enforced by
   R2 (`boundary.py:180-190`), which applies `reconcile`'s own test in its own order: a
   key already on record (`run.py:346-355`), then a re-sighting is never created
   (`run.py:360-364`), then a posting needs a title (`run.py:366-370`).
3. **A response in a shape the adapter does not read raises; it never returns `[]`.** An
   empty list is a valid answer that means "no openings", so returning one for a shape
   the adapter did not understand records an empty board. Checked, for every adapter in
   the registry, by `test_an_answer_of_the_wrong_shape_raises_and_never_returns`: 200
   with `{}`, 200 with `[]`, 200 with text that is not JSON, 404 and a refused
   connection. It demands `AdapterError`; the one exception is `[]`, where Greenhouse,
   SmartRecruiters and Workday raise `AttributeError` (`[].get`), which the runner
   records as an error all the same (`run.py:273-283`). The converse is checked too: a
   well-formed *empty* listing returns `[]` and does not fail
   (`test_a_valid_empty_listing_returns_an_empty_list`). The sitemap adapter has no valid
   empty listing and says so by raising: with no URL matching `job_url_pattern`
   (`sitemap.py:106-110`), and when pages were read and none gave a posting
   (`sitemap.py:137-152`).
4. **An entry the adapter leaves out is counted in a note, never skipped in silence; and
   when every entry is left out, it raises.** A record with no key is counted and the
   listing marked `incomplete` in Greenhouse (`greenhouse.py:62-100`), SmartRecruiters
   (`smartrecruiters.py:51-96`), Ashby (`ashby.py:79-88`, `120-135`), Eightfold (`eightfold.py:151-162`, `506-552`) and Workday
   (`workday.py:88-99`, `127-142`), where an entry has no key when it has no
   `externalPath`, no `bulletFields` and no title that is more than whitespace (`_key`,
   `workday.py:362-382`, which keeps every key recorded before unchanged); a listing of
   nothing but such records is an `AdapterError`, never an empty board, judged over
   every page of a paginated listing. The sitemap
   adapter counts the job pages it read and could not record, in one note with a count
   for each cause (`sitemap.py:268-305`), and does **not** mark the listing incomplete:
   a page that is gone is not a short listing. Checked by
   `test_a_response_where_every_record_lacks_its_key_raises` for Greenhouse,
   SmartRecruiters, Eightfold and Workday; the per-adapter counting is tested in
   `tests/test_greenhouse_smartrecruiters_fetch.py`, `tests/test_workday_smartrecruiters.py`
   and `tests/test_sitemap_adapter.py`.
5. **An adapter imports only the standard library, `httpx` and its siblings in
   `vedetta/adapters/`.** Not the database, not the configuration, not the runner.
   Checked over every module in that directory by
   `test_an_adapter_module_imports_only_stdlib_httpx_and_its_siblings`, which reads the
   syntax tree at every depth (function-level imports included), refuses `sqlite3` and
   `importlib` and any call to `__import__` or `import_module`, and allows the relative
   imports of siblings that the registry itself needs (`__init__.py:12-16`). This is
   what keeps collecting on another machine possible later: an adapter that reads no
   database can be run where there is none
   (`docs/decisions/ADR-0020-no-second-translation-layer.md`).

## 7. What the runner refuses or marks

`run.poll` calls `boundary.check` right after `fetch` and inside the same `try`
(`run.py:239-241`). The function lives in `vedetta/boundary.py`, on vedetta's side of the
boundary; it never edits the items and never touches the adapter
(`boundary.py:13-18`). Four rules:

| Rule | When | What happens | Where |
| --- | --- | --- | --- |
| R1, key collapse | Over the items that are not re-sightings: an empty key, or one key carried by items whose title, location or url differ | The poll is an **`error`**: nothing from it is recorded, nothing of that employer is closed, the adapter's notes are kept (`run.py:242-272`) | `boundary.py:154-178` |
| R2, nothing placeable | A non-empty poll none of whose items `reconcile` could place | **`error`**, the same | `boundary.py:180-190` |
| R3, key continuity | The source has keys on record, the poll returns at least `KEY_CHANGE_FLOOR` (2) distinct keys, and not one is on record | **`partial`**, once: the items are recorded, one note is added, nothing of that employer is closed that day, and the digest says `SHORT` with the reason. Not an error, so it does not recur: the next poll finds these keys known | `boundary.py:201-238`, floor at `:123`, `run.py:297` |
| R4, field drift | At least `DRIFT_MIN_FRESH` (1) fresh postings, none carrying a location, url, publication date or advert body, though each of the last `DRIFT_HISTORY` (5) postings first recorded from this source had it | A **note** only: never `partial`, never an error. Reads the database, so a replay reports it as not evaluated | `boundary.py:334-361`, constants at `:84-85`, history at `:379-407` |

Two things to know when you write an adapter. R1 and R2 do not look at re-sightings, so
they cannot catch an adapter that emits a re-sighting for the wrong key; that is the
adapter's own rule (section 4). And R3 and R4 are statements about what a poll looks like
against what is on record, which is why they notify and do not refuse.

The residuals of each rule are in `docs/improvements-backlog.md` (D20 to D30).

## 8. Building an adapter against a capture

A capture freezes one poll whole: the inputs the adapter was given, every request and
answer, and what the adapter made of them (`vedetta/adapters/capture.py:1-40`). It lets
you develop and repair an adapter against what a platform said, without asking the
platform again, and prove that a change did not alter what the adapter makes of answers
it already gets.

- **Record:** `vedetta run --record DIR`, on a **copy** of the data (`cli.py:6-7`), since
  it is a real poll that writes to the database. It writes one file per source and run,
  named `run-<run>-source-<id>-<platform>.vedetta-capture.json`
  (`capture.py:218-220`). Add `--stdout` to print the digest instead of sending it. To
  record one source only, see `docs/sources-runbook.md` section 2: syncing a watchlist
  never removes a source that is already in the database, so a shorter watchlist on a
  copy of the database does not shorten the run.
- **Replay:** `vedetta replay DIR`. It runs the **current** adapters on the recorded
  answers, with no network and no database (`cli.py:506-519`), and says per source
  `identical`, `differs` (with the lines that differ, and any recorded request the
  adapter no longer asks for) or `not replayable` (`capture.py:347`, `:501-521`). Workday
  turns "Posted 3 days ago" into a date counted from the day it runs, so on a day other
  than the capture's it compares everything but `published_at` and `content_hash` and
  says `identical except fields not comparable` (`capture.py:75`, `:504-521`). The exit
  status is 0 only if every source is `identical`.
- **Guard:** `vedetta replay DIR --guard` also evaluates `boundary.check` on each replayed
  poll (`cli.py:516-542`): sources it would refuse (R1, R2) and sources it would record
  `partial` (R3), each on a line of its own; any of them makes the exit status 1. R4
  is reported as not evaluated, because it reads the database
  (`cli.py:530-533`). A poll the guard refused during `--record` keeps the adapter's own
  output in its capture, with the refusal beside it, so a later repair can be proven on
  it (`run.py:258-265`, `capture.py:291`).
- **Where captures live, and that they are never committed.** A capture holds real
  employer data: every request and response of a poll, and what the adapter made of
  them. They are kept on the PC, **outside the repository**. `run --record` refuses a
  directory inside the project root (`cli.py:90-94`), and one it cannot write to or that
  already holds captures, before anything is polled (`cli.py:97-100`,
  `capture.py:307-340`). That refusal is a convenience, not the protection: under Docker
  the only root the program knows is the container's. The protection is the
  `.gitignore` rule `*.vedetta-capture.json` (`.gitignore:104`), because every file
  `--record` writes ends in that suffix (`capture.py:65`) wherever the directory is. It
  does **not** catch a capture renamed and copied in by hand; only reading the commit
  does. Fixtures for tests are still written by hand, anonymised (ADR-0013); a capture
  never becomes one by being copied.
- **What a capture does not hold.** No request headers (the User-Agent follows from the
  source's `identify_as`); `Set-Cookie` values are replaced at record time, and cookie
  state is **not** replayed, so an adapter that one day depends on a session cookie
  cannot be proven by replay (`capture.py:26-40`); and no R3 verdict, which is computed
  at replay from the capture's recorded known keys.

To write a new adapter: write the transport half first (the request, the 404 and
non-JSON checks) with `fetch` returning `[]`; record the one request against a demo
board; read the undocumented facts from the capture; iterate the mapping with
`vedetta replay DIR`. The wrong-shape, empty-listing and import contract tests apply the
moment the adapter is registered. The judgement tests stay yours: the location, the key
policy, what counts as keyless.

## 9. Repairing a shape change

Example: a platform renames the field its postings are keyed by, so every record of one
adapter lacks its key. Greenhouse and SmartRecruiters raise on exactly that
(`greenhouse.py:87-96`, `smartrecruiters.py:79-90`), so nothing is recorded and nothing
of that employer is closed, and the digest says so in its health section
(`digest/render.py:203-206`):

```
  FAILED  <employer> (greenhouse)
          all <n> postings came without an 'id', the only stable key this adapter
          accepts - the response has changed shape
```

After `SILENT_AFTER` (10) runs without an `ok` or a `partial` it is reported as silent rather than
as today's failure (`run.py:99`). A different adapter that returned items under a
collapsed key would be stopped by R1 instead, with its own reason (section 7). The repair:

1. On a copy of the data, `vedetta run --record NEW --stdout`. The failed poll is
   recorded too: its capture holds the adapter's own error.
2. Read the new shape in `NEW/run-<run>-source-<id>-<platform>.vedetta-capture.json`
   (the response bytes are stored encoded, `capture.py:109-110`).
3. Fix the adapter, where the fix has always gone: its `fetch` loop.
4. `vedetta replay NEW --guard`. On a platform answered in one request (Greenhouse,
   Ashby), the repaired source reads `differs` (the capture holds the failure, and the
   difference is the repair) with the guard line `passes`. On a platform that reads a
   detail page per new posting (SmartRecruiters, Workday, the sitemap), the failed poll
   stopped before any detail page was asked, so a posting not yet on record makes the
   repaired source `not replayable`, naming the detail request that was never recorded;
   the repair is then proven by a second `vedetta run --record NEW2 --stdout` on a fresh
   copy, with the fix in place. Every other source is `identical`, or `identical except
   fields not comparable` for Workday on another day.
5. `vedetta replay OLD`, on a capture of the same adapter kept **from before** the change:
   every source `identical`. Keys and hashes are unchanged for the old shape. This is the
   step that captures are kept for; a capture deleted after its run cannot be used here.
   For Workday the status is `identical except fields not comparable`, since OLD is from
   another day, and the exit status is then 1 all the same; read its lines rather than
   the exit code.
6. Add a fixture test for the new shape, written by hand and anonymised.
7. A human commits and deploys.

## 10. What starts by itself

`tests/test_adapter_contract.py` is parametrized over `ADAPTERS` itself (its module
docstring says so). Tests are cited by name rather than by line, because lines move.
**A new adapter is checked the moment it is in the registry**, with one edit to that file
(below). What it checks, on 82 collected tests today:

- **The shape of the class.** The registry key equals `platform`
  (`test_the_registry_key_is_the_adapters_platform`); `fetch` has `source`,
  `known_keys`, `detail_budget`, `progress` (`REQUIRED`,
  `test_fetch_accepts_the_four_arguments_the_runner_passes`); the class builds with no
  arguments (`test_an_adapter_is_built_with_no_arguments`); `params` is a `frozenset`
  of non-empty strings (`test_params_is_a_frozenset_of_names`); `params` includes
  `identify_as` (`test_every_adapter_declares_identify_as`); `run.ADAPTERS` and
  `configstore.ADAPTERS` are the registry itself
  (`test_run_uses_the_registry_itself_not_a_copy`).
- **The identity.** For every profile in `IDENTITIES`, every request `fetch` sends
  carries that profile's User-Agent, with the note present for exactly the non-default
  ones (`test_every_request_goes_out_under_the_sources_profile`). That test answers 404
  to everything and needs your adapter to send **at least one request** from
  `CONTRACT_SOURCE` in that file; if it needs a key the contract source lacks, the test
  says so and you extend it. The tests below use the same source.
- **What `fetch` does with an answer** (rules 3 and 4 of section 6). Over every adapter
  and five answers - 200 `{}`, 200 `[]`, 200 text that is not JSON, 404, a refused
  connection - `fetch` raises, and sent at least one request
  (`test_an_answer_of_the_wrong_shape_raises_and_never_returns`; it demands
  `AdapterError`, and also `AttributeError` for `[]`). The platform's well-formed empty
  listing returns `[]` (`test_a_valid_empty_listing_returns_an_empty_list`). A response
  in which every record lacks its key raises, for Greenhouse, SmartRecruiters and Workday
  (`test_a_response_where_every_record_lacks_its_key_raises`). These tests send nothing
  over a network: they install a stand-in transport through `adapter.transport`
  (`base.py:154`) and stub the retry sleep.
- **What an adapter imports** (rule 5): every module in `vedetta/adapters/`
  (`test_an_adapter_module_imports_only_stdlib_httpx_and_its_siblings`), and the check
  itself against a file that breaks it
  (`test_the_import_check_itself_refuses_what_it_should`).

**Edits a new adapter needs, on purpose.**

- `tests/test_adapter_contract.py`: `test_every_platform_but_the_sitemap_has_an_empty_case`
  fails until your platform has an entry in `EMPTY_LISTING` - its well-formed empty
  response - or is excluded there in writing, with the reason, as the sitemap is (it has
  no valid empty listing). The all-keyless case (`KEYLESS`) is per platform too: add
  yours if your adapter has a key that can be missing.
- `tests/test_identity.py::test_every_profile_sends_the_same_number_of_requests` fails
  until your platform has an entry in its `COUNTED` table (a small board and the number
  of requests it costs), so a new adapter cannot skip the check that no profile changes
  how much is fetched.

Not checked by any of these: that `resighting` is used well, that the mapping of fields
is right, and that a key is the platform's own and stable. Those are the author's tests,
written against a capture (section 8) and a fixture (next section). What the tests above
did when this section was first written (an in-process experiment with two throwaway
classes, before the tests of rules 3 to 5 existed) is not repeated here: the counts it
gave are out of date.

## 11. The fixture for `fetch` on stand-in clients

Copy `tests/test_greenhouse_smartrecruiters_fetch.py`, no network:

- `_Response` and `_Base` (`:18-32`) and a client implementing **only the verbs your
  adapter calls** (`:3-4`; Greenhouse's is `:37-44`);
- replace the adapter's client: `monkeypatch.setattr(adapter, "client", lambda: client)`
  (`:57-61`), then assert on the returned `RawPosting` list (`:64-`).

For several requests per posting, copy `tests/test_partial_listings.py:58-90`. To test
through the runner, register a stub with `monkeypatch.setitem(run_mod.ADAPTERS, "stub", ...)`
(`tests/test_partial_listings.py:180`, `tests/test_reconcile.py:292`).

## If the platform is `eightfold`

The adapter is written (`vedetta/adapters/eightfold.py`), registered, and **deployed
on 2026-12-09**. It was run against the real board once, on a copy of the data with
`--stdout` and `--record` (2026-12-09, changelog): two polls, both `ok`, the capture
replayed offline identical. What it knows of the platform is that trial and one earlier
set of read-only measurements; where they were silent it reads conservatively.

The production watchlist holds one `platform: eightfold` source, enabled. Before it
could be polled, the operator added to that entry, on 2026-12-09 after a rehearsal on a
copy (not visible in this repository):

1. **`domain`**, the employer's own domain as the board knows it - a bare host with at
   least one dot, no scheme, path or port. Without it the poll is an error naming the
   key (`eightfold.py:642-647`) and no request is sent; the board itself answers 422.
   Done on the trial copy, where the board answered with it; applied in production on
   2026-12-09.
2. **`identifier`** must be the tenant alone, the `<tenant>` of `<tenant>.eightfold.ai`
   (`eightfold.py:635-639`). The address is built from it and from nothing else:
   `endpoint` is not read, so it may stay as the board's `/careers` page for the human.
3. Nothing a sitemap reads: once the adapter is registered the watchlist editor refuses
   `job_url_pattern`, `language` and the other sitemap keys on this source, by name
   (`configstore.py:486-514`), and sync drops them (`config.py:160-163`). Read the entry
   before the next save.
4. **`verified_on`**, after a trial on a copy of the data with `--stdout` (runbook
   section 2.3) shows real postings. The trial is done (2026-12-09): 2,120 postings
   read, every one with title, place, date and address. Both, `domain` and then
   `verified_on`, were applied on the production entry on 2026-12-09.
5. **The first reading** lasted 80 minutes on the trial (267 listing requests and
   2,120 details). The run lock holds through it: every
   request the run sends refreshes it, and it is taken over only after 30 minutes with
   no refresh (`runlock.py:45`, `:48`), so a run started meanwhile is
   refused with "a run started by ... is still in progress" instead of running
   alongside. What is still true: whatever starts in those 80 minutes is refused, the daily run
   included - it exits 3, the scheduled wrapper mails a failure, and no digest goes out
   that day. Start it by hand well clear of the daily run.

**How the listing is walked** (`_list`, `eightfold.py:205-454`). The board's
answers lag behind its changes by minutes: after a posting is added or taken down, some
answers still come from a copy of the list as it was, interleaved with answers from the
current one, each with its own `count`. Measured twice. On 2026-12-08 a copy lacked four
postings just added at the top (`count` N, then N+4, then N). On 2026-12-09, during the
first reading, 15 of 266 answers - the first 12, one more, and two near the 180th - came
from a copy still holding three postings taken down early in the walk,
in the middle of the list (between about positions 130 and 1,450), not at its top: the
pages of those answers matched the others' at the top and were shifted by three deep
in the list. So the two copies (the "views" below) differ wherever the change was, not
only at the top. A walk by fixed offsets loses postings each time the answers move from
the longer copy to the shorter, below the point where they differ. So the walk is
anchored on ids:

- each request starts two positions before the furthest point read (`STEP`,
  `eightfold.py:43`), counted in the poorest view of the last `RECENT` answers
  (`:51`), so consecutive pages overlap whichever view answers. The correction
  assumes the extra postings sit above the page; where they sit below it - a removal
  further down - it overlaps more than it needs to: more requests, nothing lost;
- a page is **linked** when its first keyed entry has already been read, or when it
  starts at 0 (`_linked`, `:735-744`); keyless entries before that entry are
  stepped over. A linked page leaves no gap among the postings every view holds,
  because the views share their order;
- an unlinked page is asked again `BACK_OFF` earlier (`:46`), at most
  `MAX_BACK_OFFS` times (`:47`, twenty positions back); one that still cannot
  be linked is said in one note, the poll is SHORT, and the walk goes on;
- a page that begins inside a run of positions without an id cannot link, and
  stepping back would only find pages that gain nothing: once a position without an id
  has been counted - which makes the poll SHORT whatever else is read - such a page is
  taken as it is (`:327-338`), so the run cannot hold the walk. Each position
  without an id is counted once however many overlapping pages read it, told by its
  place among the keyed entries (`_absorb`, `:506-552`); where it cannot be
  told - views more than a page apart, a page inside a run after the views changed -
  it is counted again rather than not at all, and the number is bounded by what the
  fullest view holds beside the keyed postings read (`:695-702`): exact on one
  view read whole, never below the positions read, never 0;
- the walk ends at a linked short page or past the largest `count` seen; a FULL page
  reaching past every count declared means the board holds more than it says, and is
  said, the poll SHORT (`:363-371`); the
  distinct ids are compared with the **smallest** `count` seen (`:441-453`): a whole
  walk collects at least the poorer view, while the larger would call every walk begun
  on the poorer view short by k;
- a walk that never read start 0 on an answer with the largest `count` asks it
  again, up to `TOP_AGAIN` times (`:58`, rule `:404-436`): that covers postings a
  longer view holds at its top - added ones a stale view lacks, or taken-down ones a
  stale view still holds there. If it still has not - or the views differ by more than
  a page - and an open posting on record was not seen, the poll is SHORT. Where the longer
  view is a stale one still holding postings taken down mid-list, its top holds nothing
  the walk lacks, and those postings are the open ones on record not seen: the poll is
  SHORT for nothing, and that day's closures wait for the next whole poll (backlog D31);
- at most `MAX_REQUESTS` listing requests (`:61`), back-offs included, past
  which the poll is SHORT with a note;
- a switch of snapshot (measured 2026-12-16: the board serves its listing as a
  snapshot replaced every ten minutes, old and new answers not interleaved at the hour
  of the daily run): when `SWITCH_RUN` answers in a row (`:84`, 16) carry a `count`
  that no earlier answer of the walk carried (`_switched`, `:705-716`; checked at
  `:353-355`), the walk is dropped and the listing read again from the top, once
  (`_restart`, `:456-473`), with a note. The walk read again keeps two things of the
  dropped walk: its tops - the counts it read at start 0 - and the open postings on
  record it read, which count as seen in the top's check and come back re-sighted after
  the walk's own, never read as new, never closed by this poll and never counted
  against `count`. It shares the request count, so `MAX_REQUESTS` counts both. A count
  seen before (copies answering in turn) or a shorter run (a stale page) does not
  restart it; a second switch during the walk read again is met by the rules every walk
  has, the kept postings counted as seen. Blind spots: a switch met in a walk's last 16
  answers, or confirmed only by the re-asks of the top, is not restarted on; one that
  leaves `count` unchanged is not seen as one.

The property, tested against stand-ins with two views on every rhythm of answers and
with postings added and removed mid-walk (`tests/test_eightfold.py`): every posting
present on every view answered is collected, or the poll is SHORT. Never an `ok` poll
missing one; nor one missing a posting on record that any view answered, unless k or
more postings are taken down during the walk after the top was read on the poorer view -
the fuller view's count then falls to the one already read, and its top is not asked
again. A walk read again after a switch changes the second half. What is tested, on a
board of 400 where views that change for good restart the walk
(`test_an_ok_poll_that_restarted_saw_every_posting_on_record_its_second_walk_met`): an
`ok` poll that restarted collected every posting on record that the dropped walk read,
and every one that a view answered during the walk read again. What it may still miss,
and close: a posting on record that only the dropped walk's answers held, on pages it
did not read; and a posting absent while the walk read again passes its place and put
back afterwards, which the dropped walk had not reached. A posting taken down and put
back while the walk is read again is kept when the dropped walk read it
(`test_a_posting_taken_down_and_put_back_is_not_closed`); one taken down at the switch,
which the dropped walk had read, is not closed by this poll: it stays open as long as
some answer still holds it, as with the code before.

Against the code before the restart (6e131e8) - accepted by the operator, 2026-12-17,
within these bounds. With one switch per walk, and with switches ten minutes apart as
measured on the board, the fourth review's 11,448 stand-in cases found none worse than
the code before; so did this change's own stand-in suite of 739 polls (the table in
backlog D31). With several switches within one walk - not observed on the board - the
restart moves the moment each place is read, and cases go both ways: on 4,000 random
cases with 1 to 4 switches within 110 requests, 42 wrong closures and 44 SHORT polls
where the code before was whole, against 54 wrong closures made only by the code before
and 231 of its SHORT polls now whole and right. How it can be worse:

- a switch, then a posting taken down and put back beyond the point the dropped walk
  reached, which the old walk read while it was there;
- a second switch after the moment the old poll would have ended;
- a poll the old code ended SHORT for another reason, now `ok`, with the limits of any
  `ok` poll.

At the real paces, 1.0 s against 1.5 s, a few cases differ with no restart at all, from
the pace alone (9 in the fourth review).

It assumes the views agree on the order of the postings they share: a posting
re-dated to the top during the walk can be missed, as on any offset walk. It does not
assume they differ only at the top - the board does not - and what each kind of lag
costs is below.

**What a lag can cost an `ok` poll.** A posting still open that was listed before the
change - every one on record - is on every view the board serves, the current one and
any stale one, so the property above covers it: no row below misses one. A posting
added since is on the current view only, and a lag can leave it for the next poll.
What a lag can do is keep a posting that is gone for one more day, or
leave a new one for the next poll. "Run" is the real `_list` against stand-ins on
boards of 95, 400 and 2,120 positions, one to four postings changed at a random place,
seven rhythms of stale answers, 40 trials each (`sim_lag.py`, kept outside the
repository); "reasoned" is from the code alone.

| The change, and what the stale answers show | An open posting missed | A taken-down posting kept a day | A new posting left for the next poll | SHORT, and why |
| --- | --- | --- | --- | --- |
| Taken down mid-list; stale answers still hold it (measured 2026-12-09) | Never (run) | When a stale page covering its place was read: seen today, closed tomorrow (run). With the measured rhythm and place, none: the walk collected exactly the current list. In the code of 2026-12-17 (deployed 2026-12-18), also when the walk restarted after the dropped walk had read it (reasoned) | - | When the top was read only on current answers and a stale `count` came later: the top rule asks eight times, meets no stale answer, and the taken-down postings are the open ones on record unseen - SHORT for nothing, closures delayed until the next whole poll (run: 22 of the 23 walks that met a stale answer deep in the walk; none with the measured rhythm). In the code of 2026-12-17 (deployed 2026-12-18) the measured rhythm restarts the walk - after the first twelve stale answers the current `count` is new to it, and sixteen of it in a row are a switch - and still ends whole, the dropped walk's tops being carried: 294 listing requests instead of 267 at 2,120 (`test_the_rhythm_of_2026_12_09_still_ends_whole`). The other "run" figures in this table predate the restart and were not run again. Costs more overlap above the change (run: up to about 354 requests at 2,120 under strict alternation, against 265) |
| Taken down at the top; stale answers hold it there | Never (run) | When a stale answer at start 0 was read (run). In the code of 2026-12-17 (deployed 2026-12-18), also when the walk restarted after the dropped walk had read it: kept and re-sighted, not closed by that poll, open as long as some answer still holds it, as with the code before (tested) | - | As above (run: all 14 walks that met a stale answer deep in the walk) |
| Added at the top; stale answers lack it (measured 2026-12-08) | Never (run) | - | When no answer at start 0 came from the current view, the eight re-asks included; not on record, so nothing is closed for it (run). In the code of 2026-12-17 (deployed 2026-12-18), also when a walk read again after a switch meets the current count as its largest and only the dropped walk read its top: that top is not asked again, and only postings on record are kept from the dropped walk (reasoned) | Never for this alone: the added posting is not on record (run) |
| Added mid-list; stale answers lack it (not measured: the board lists newest first) | Never (run) | - | When only stale pages covered its place; the top rule does not help, both tops being alike (run) | Never for this alone (run) |
| Both at once, equal `count`: added at the top and taken down further down | Never (run) | Sometimes (run) | Sometimes (run) | The walk cannot tell the views apart by `count`: pages shift, step back and link, at a cost in requests - up to the cap of 700 under strict alternation (6 of 71 walks, SHORT); "listing was N short" when neither changed posting was read (SHORT); on a board of 95 a shortfall past the tolerance fails the poll (11 walks, nothing recorded) (run) |
| A posting re-dated to the top mid-walk | Can be, as on any offset walk (reasoned) | - | - | - |

**What it costs**, at the measured size (about 2,080 positions), with a pause of 1.0 s
before every request (`POLITE_DELAY`, `eightfold.py:68`; 1.0 s by the operator's decision
of 2026-12-17, deployed 2026-12-18, 1.5 s before): about 260 listing requests when the views
agree (about 4 min 20 s of pauses, 260 s), about 350 when two views four apart answer at
random (about six minutes), with on average about one more
to read the top again at the end; then one detail per new posting
within the detail budget of 150 (two and a half minutes more). A walk read again after a
switch adds the dropped walk's requests, at most about another 260. Measured 2026-12-17,
two polls by day, one at each pace: at 1.0 s, 259 listing requests in 6 minutes, then 150
details, 589 s in all, every answer 200; at 1.5 s, 281 listing requests had taken 9
minutes (about 1.92 s each, an answer taking about 0.35 s). Views eight or more apart
can reach the cap of 700, in strict alternation or at random (32 walks in 100 at k 8-12
in the reviewer's simulation), and the poll is then SHORT. A first reading has no budget: about 2,080
details, some 35 minutes of pauses. Measured on the trial of 2026-12-09, at 1.5 s: the first
reading took 80 minutes - 267 listing requests (one of them the expected refusal asked
again) and 2,120 details, about 2,390 requests - and the daily poll after it 8.9
minutes, 267 listing requests and 6 details. In the listing, 262 steps of 8 and 3 of 5,
no page left unlinked, the last page 9.

The first request of a connection is answered 429 with no `Retry-After` and asked once
more after 6 s (`FIRST_429_WAIT`, `eightfold.py:72`; `base.py:406-425`). That
refusal is expected and, the first time in a poll that the second answer is 200,
**not reported** (operator's decision of 2026-12-08; `Adapter._worth_saying`); a capture
of the poll still holds both exchanges. A second one in the same poll is said: a session
lost mid-poll would otherwise cost a wait per request with no trace. Any other retry is still noted, and a second bare 429 is a refusal. The whole
poll is one client, so the session cookie the board sets on that first 200 is sent with
every later request: the poll costs one refusal, not one per request. On the trial
that one refusal was the only one in 80 minutes: one client and one cookie held for the
whole first reading.
