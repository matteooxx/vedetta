# The agent interface: `vedetta api v1`

**Date:** 2026-12-15. **Status:** the contract decided for Phase 1. **Part of it is built in
the repository: the core, the extractions, the read verbs, and the command
`vedetta api v1`, through which the read verbs are reachable from the command line. They
are in the image deployed on 2026-12-20; nothing is installed on the host, so no agent
can call them.** This document and ADR-0021 are the contract itself.
The code and tests of Phase 1 (listed in ADR-0021, Phase 1) build what it describes, and
their tests must hold it. Not built yet: the host gate. After it come the person's
measurements and the installation on the host (a measurement on a coherent copy before
the installation, the installation, then a latency measurement through the installed
gate) and a parity check. The decision and its reasons are in
[`decisions/ADR-0021-agent-interface-behind-a-host-gate.md`](decisions/ADR-0021-agent-interface-behind-a-host-gate.md).

The form of section 1 rests on the entry criterion E1 (a forced-command key and a
per-account sudo rule surviving an upgrade of the host's operating system), which is not
confirmed; if it fails, ADR-0021 and this document are revised.

Where something is not fixed yet, this document says so and does not choose. Section 12
lists those points. File and line references are to the code of this branch, with the
command `vedetta api v1` in it. Every example
uses invented names and `.invalid` hosts: this repository is public (ADR-0013).

## 1. How an agent reaches it

An agent calls the gate over SSH, with its own key, and passes a version and a verb:

```sh
ssh <gate account>@vedetta-host.invalid v1 runs --limit 5
```

- **The gate** is `ops/vedetta_ops.py`, installed on the host. sshd runs it as the forced
  command of `<gate account>`, an account with no password. Each agent's key is one line
  in that account's authorized keys:

  ```text
  restrict,command="<shim> <agent-name>" ssh-ed25519 AAAA... <comment>
  ```

  The shim (`ops/gate-shim`) runs
  `exec sudo -n <installed gate> --caller "$1" -- "$SSH_ORIGINAL_COMMAND"`. The agent's
  text reaches the gate as one argument.
- **The caller's name** is `<agent-name>` from that line, read from the host's own file.
  Nothing the agent sends can set or change it. Another agent has another key, and so
  another name.
- `restrict` removes the terminal and forwarding. The account has no password and no other
  key. sudo resets the environment, so nothing the client set reaches the gate.
- **The gate never invokes a shell.** It splits the agent's text into tokens, accepts only
  its grammar, and builds argument lists. It refuses a call that carries `;`, `$(`,
  `--root` or `../`, a call with oversized stdin, and a call with no version.
- **Only caller verbs are accepted.** The gate also uses some in-image verbs itself:
  `hold-lock` and `copy-make` (Phase 2). Those, a direct production `config-save` (reachable
  only through `propose`, Phase 3), a direct `copy-drop` and `confirm` all answer
  `unknown_verb` to a caller.
- **Permissions are per caller**, in the installation's manifest. The classes are `read`,
  `copy` and `propose`. In Phase 1 only `read` has verbs.

Nothing new listens anywhere: no port, no route, no service. The web interface is
unchanged, and none of these verbs uses it, except `health`, which reads it.

## 2. Versions

- **The version is the first token of every call**: `v1 runs`. A call with no version, or
  with one the gate does not serve, is refused with `unsupported_version`, exit 2.
- **Within a version, changes are additive only.** A key, a verb or an error code may be
  added. None is removed or renamed, and no type changes.
- **Clients treat an error `code` they do not know as a failure.**
- **A breaking change is served as `v2` beside `v1` for at least one deploy.** It is
  announced in the changelog. Keys due for removal are first listed in a `deprecated`
  field.
- **The shape is guarded by tests.** There is one golden JSON file per verb, produced from
  an invented fixture database. A removed or renamed key, or a changed type, fails
  a test.

## 3. The envelope

Every answer is one JSON document on stdout:

```json
{"api": 1, "verb": "runs", "caller": "<agent-name>", "target": {"kind": "prod"},
 "ok": true, "data": {"...": "..."}, "error": null, "contract": true,
 "truncated": false, "seq": 0, "elapsed_ms": 0, "at": "<ISO-8601 UTC>",
 "gate_version": "<gate version>", "image_id": "<image id>"}
```

| Field | Meaning |
| --- | --- |
| `api` | The contract version the answer follows: `1` |
| `verb` | The verb called |
| `caller` | The caller's name, from the authorized-keys line of the key used (section 1) |
| `target` | What the answer is about. Section 5 |
| `ok` | `true` when the call succeeded |
| `data` | The verb's answer. Section 6 says what each verb answers |
| `error` | `null` when `ok`, otherwise `{code, message, detail, retry}`. Section 4 |
| `contract` | Whether the answer's shape is the contract's. The only verb ever designed to answer `false` was a read-only SQL verb, which is left out. Every verb here answers `true` |
| `truncated` | `true` when the answer was cut at the size cap (section 7) |
| `seq` | The ledger's sequence number for this call. It is the request id every answer carries, and the key to the call's record in the ledger (section 9) |
| `elapsed_ms` | How long the call took. A stall on opening the database shows here (section 8) |
| `at` | A UTC ISO-8601 timestamp |
| `gate_version` | The version of the installed gate that answered |
| `image_id` | The ID of the image the call's container ran. Containers are selected by ID, never by tag |

Inside the image, `vedetta api v1` fills every field and measures `elapsed_ms` itself,
but puts `null` in `seq`, `caller`, `gate_version` and `image_id`: the gate replaces
those four, and may replace `elapsed_ms` with its own total (operator, 2026-12-15).
`verb` is `null` when the call names no version the command serves, or no verb of it.

## 4. Errors and exit codes

`error = {code, message, detail, retry}`. `code` comes from this closed list:

| Code | Where it is used | Exit | `retry` |
| --- | --- | --- | --- |
| `bad_request` | On production, `config-save` without `--expected` (Phase 3). Also an argument outside what a verb accepts (section 6) | 2 | `never` |
| `unknown_verb` | A verb outside the caller grammar: `hold-lock`, `copy-make`, a direct production `config-save`, a direct `copy-drop`, `confirm` | 2 | `never` |
| `unsupported_version` | No version, or one this gate does not serve | 2 | `never` |
| `forbidden` | Proposing `copy-drop` on another caller's copy (Phase 3) | | |
| `not_found` | An id that does not exist, for `run`, `source` and `posting` (section 6) | 1 | `never` |
| `database_missing` | The database file does not exist. Nothing is created | 1 | `never` |
| `database_unreadable` | The file is not a readable database | 1 | `never` |
| `run_in_progress` | A run holds the lock. A lock-taking action is refused before it starts, and a command that meets the lock between the check and exec exits 3 (`cli.py:115-118`) | 3 | `after_lock` |
| `lock_lost` | The run lock was lost during an action (Phase 3). The exit status is not fixed: see section 12 | | |
| `interface_down` | (name only). An interface that does not answer is reported inside `health`'s answer, not as this error (section 6) | | |
| `config_invalid` | A configuration text that does not validate; the file is untouched (Phase 3) | | |
| `config_conflict` | The file changed since the digest the caller gave; the file is untouched (Phase 3) | | |
| `confirmation_required` | (name only) | | |
| `confirmation_expired` | A proposal reached its lifetime without a confirmation (Phase 3) | | |
| `precondition_changed` | A value bound into a proposal differs at confirmation (Phase 3) | | |
| `deploy_incomplete` | The deploy script's stage file says a deploy is not finished. Possible only once the installation's deploy script keeps that file (Phase 4) | | |
| `busy` | Named only as one possible answer when a read meets another in flight, which is open (section 12, item 1) | 3 | |
| `cap_reached` | (name only). The caps are per caller, from Phase 2 | | |
| `operation_failed` | An operation's script failed or wrote no result (Phase 4) | | |
| `internal` | (name only) | 1 | `never` |

`retry` is one of `never`, `after_lock`, `after_deploy`, `later`.

The exit codes are 0 ok, 1 failed, 2 refused by the contract, and 3 busy or lock held.
The 3 mirrors the command line's own 3 for a held lock (`cli.py:115-118`).

An empty cell means the code is not yet tied to an exit code or a `retry` value.
"(name only)" means the code is listed without a described use. The mapping in
`vedetta/api/core.py` holds only the filled cells. The gate's refusals are built with the
gate, and this table is completed then (section 12).

## 5. Targets

- **A caller never passes a path.** A target is `prod` or `copy:<id>`, where `<id>`
  matches `^[a-z0-9-]{1,40}$`. The gate maps targets to directories on the host from its
  own manifest.
- **Every answer names its target**: `{"kind": "prod"}`, or, from Phase 2,
  `{"kind": "copy", "id": ..., "made_at": ..., "prod_run_at_copy": ...}`.
- **In Phase 1 every read is of production.** Copies arrive in Phase 2. A Phase 1 call
  names no target (`v1 runs`).

## 6. The Phase 1 verbs

All of them are reads, and reads are free: any caller with the `read` class may call any
of them. None changes anything.

### Answered inside the image

Each call runs `vedetta api v1 <verb>` in a short-lived container (section 8).

| Call | Answers |
| --- | --- |
| `runs [--limit N] [--before ID]` | For each run: its state, shown `interrupted` when a run has shown no sign of life for 10 minutes (`progress.py:30`); its trigger; whether it was seeding; its digest state, one of `sent`, `queued`, `seeded`, `never_reported`, `nothing_to_report` (below); its polls counted by outcome; its first-seen and workable counts |
| `run ID` | The run's progress snapshot and every poll of the run: source, employer, platform, outcome, `http_status`, `item_count`, `duration_ms`, `error`, `note` |
| `sources` | Each source with `verified_on`, `enabled`, health, parameters, whether this build has its adapter, its last poll and its silent stretch; the employers no source watches, and the no-route rule's account of them (below) |
| `source ID [--polls N]` | One source's poll history |
| `postings [selection] [--limit N] [--before ID]` | Postings selected by the web interface's selection fields, with a cursor. A posting's `raw` is never returned |
| `posting ID [--text]` | One posting: labels, places, skills, triage and its events, sightings, where its text came from. The text itself only with `--text` |
| `outbox` | The queued digests and their ages |
| `outbox-show RUN` | One queued digest |
| `digest-preview RUN` | The run's digest rebuilt, as `vedetta digest --run N --stdout` prints it. Nothing is queued |
| `config NAME [--example]` | `NAME` is one of `profile`, `watchlist`, `rules`, `settings` (`CONFIG_NAMES` in `vedetta/api/reads.py`; never `review`, the optional AI review's file, which the web interface's editor also serves). The file's text, its digest, and whether it is the shipped example |
| `config-check NAME` | Takes a candidate text on stdin. Answers whether it would save and its predicted effect on open postings. Nothing is saved |
| `dedupe-report` | What `vedetta dedupe --apply` would change |
| `backfill-report` | What `vedetta backfill-text --apply` would change |
| `check` | The database integrity check, run whole. Slow by nature: about 4 s on production on 2026-12-10 (changelog) |

### Answered by the gate itself (not built yet)

These start no container.

| Call | Answers |
| --- | --- |
| `lock` | Production's run lock: its holder, its age, and `stale: true` once it is old enough to be taken over (30 minutes, `runlock.py:45`) |
| `health` | The web interface's `/health`, fetched over the host's loopback, and how long it took in ms. Also the size of the database's `-wal`, read with `stat` only. An interface that does not answer is reported as `interface: {reachable: false, error}` |
| `ledger` | The caller's own records in the ledger |

The keys of each verb's `data` are fixed by the golden files (and, for the gate's
verbs, by the gate's tests once it is built). This document records them as each verb is built, below. For a verb
not built yet it says what the verb answers, not under which keys.

### The keys of `data`

The read verbs are built in two halves, both in `vedetta/api/reads.py`. The first half answers
`runs`, `run`, `sources`, `source`, `postings` and `posting`. The second answers
`outbox`, `outbox-show`, `digest-preview`, `config`, `config-check`, `dedupe-report`,
`backfill-report` and `check`. Their golden files are in `tests/api_golden/`, and
`tests/test_api_reads.py` checks this table against them.

Each cell gives the keys of `data`, then the keys of each entry of a list, or of an object,
that `data` holds; `effect.lost` names the entries of `lost` inside `effect`. A row with a
file's name after `config-check` adds that file's `effect`.

| Verb | Keys |
| --- | --- |
| `runs` | `data`: `runs`, `next_before`; `runs`: `id`, `started_at`, `finished_at`, `state`, `trigger`, `seeding`, `error`, `digest`, `polls`, `first_seen`, `workable` |
| `run` | `data`: `snapshot`, `polls`; `snapshot`: `run_id`, `state`, `started_at`, `finished_at`, `heartbeat_at`, `trigger`, `error`, `sources_total`, `sources_done`, `outcomes`, `current`, `events`, `seconds`; `polls`: `source_id`, `employer`, `platform`, `outcome`, `http_status`, `item_count`, `duration_ms`, `error`, `note` |
| `sources` | `data`: `sources`, `unwatched`, `no_route`, `silent_after`; `sources`: `id`, `employer`, `employer_key`, `employer_enabled`, `platform`, `identifier`, `endpoint`, `job_url_pattern`, `job_url_exclude`, `discovered_by`, `evidence`, `verified_on`, `verified_note`, `enabled`, `health`, `params`, `has_adapter`, `polled`, `last_poll`, `silence`; `unwatched`: `key`, `display_name`, `careers_url`, `open_postings`, `last_seen`, `last_polled`, `gap`; `no_route`: `pending`, `batches`, `due_total`, `without_route`, `wait_days`, `limit` |
| `source` | `data`: `source`, `polls`; `source`: `id`, `employer`, `employer_key`, `employer_enabled`, `platform`, `identifier`, `endpoint`, `job_url_pattern`, `job_url_exclude`, `discovered_by`, `evidence`, `verified_on`, `verified_note`, `enabled`, `health`, `params`, `has_adapter`, `polled`, `last_poll`, `silence`; `polls`: `run_id`, `outcome`, `http_status`, `item_count`, `duration_ms`, `error`, `note` |
| `postings` | `data`: `selection`, `postings`, `total`, `next_before`; `selection`: `scope`, `state`, `q`, `employer`, `place`, `label`, `triage`, `skill`, `mode`, `age`, `unseen`, `first_run`; `postings`: `id`, `employer_id`, `title`, `location`, `url`, `published_at`, `first_seen_run`, `last_seen_run`, `closed_run`, `is_pipeline`, `dup_of`, `workable`, `blocked_by`, `is_remote`, `is_hybrid`, `employer`, `employer_key`, `triage`, `runs_unseen`, `unseen`, `no_route`, `labels`, `places`, `skills_have`, `skills_missing` |
| `posting` | `data`: `posting`, `triage`, `triage_events`, `sightings`, `text_origin`; `posting`: `id`, `employer_id`, `title`, `location`, `url`, `published_at`, `first_seen_run`, `last_seen_run`, `closed_run`, `is_pipeline`, `dup_of`, `workable`, `blocked_by`, `is_remote`, `is_hybrid`, `employer`, `employer_key`, `triage`, `runs_unseen`, `unseen`, `no_route`, `labels`, `places`, `skills_have`, `skills_missing`; `triage`: `state`, `note`, `decided_at`; `triage_events`: `state`, `note`, `at`, `source`; `sightings`: `run_id`, `source_id`, `platform`, `platform_key`; `text_origin`: `origin`, `stored_at`, `length` |
| `posting --text` | `data`: `posting`, `triage`, `triage_events`, `sightings`, `text_origin`, `text` |
| `outbox` | `data`: `readable`, `error`, `queued`, `oldest_queued_hours`, `stale_after_hours`, `stale`, `runs`; `runs`: `run`, `queued_hours` |
| `outbox-show` | `data`: `run_id`, `subject`, `body` |
| `digest-preview` | `data`: `run_id`, `subject`, `body` |
| `config` | `data`: `name`, `text`, `digest`, `is_example` |
| `config-check` | `data`: `name`, `would_save`, `error`, `effect` |
| `config-check profile` | `data`: `name`, `would_save`, `error`, `effect`; `effect`: `kind`, `postings`, `before`, `after`, `moves`, `lost`, `lost_total`, `gained`, `gained_total`; `effect.lost`: `title`, `location`, `was`, `was_why`, `now`, `now_why`; `effect.gained`: `title`, `location`, `was`, `was_why`, `now`, `now_why` |
| `config-check settings` | `data`: `name`, `would_save`, `error`, `effect`; `effect`: `kind`, `changes`; `effect.changes`: `key`, `was`, `now` |
| `dedupe-report` | `data`: `pairs`, `closed_run`; `pairs`: `keep_id`, `keep_url`, `drop_id`, `drop_url`, `title`, `employer`, `locales` |
| `backfill-report` | `data`: `read`, `with_text`, `without_text`, `unreadable`, `already_stored`, `by_platform` |
| `check` | `data`: `ok`, `objects`, `quick_check` |

What the keys hold, where the table does not say:

- **Paging.** `--limit`, and `--polls` of `source`: default 50, largest 200. 200 is the page
  the web interface asks `facets.page` for. A value outside 1 to 200 is `bad_request`.
  `runs` and `postings` answer newest first, by id. `--before ID` answers the entries
  with an id lower than `ID`. `next_before` is the id to pass for the next page, and
  `null` on the last page.
- **Flags** stored as 0 or 1 are answered `true` or `false`: `seeding`, `enabled`,
  `employer_enabled`, `workable`, `is_remote`, `is_hybrid`, `unseen`, `no_route`, and
  `is_pipeline`,
  which may also be `null`.
- **`runs`.** `state` is `progress.snapshot`'s, so a `running` run with no sign of life
  for 10 minutes reads `interrupted`. `digest` is the state from
  `vedetta/digest/status.py`, answered as a stable identifier, not as the label
  `vedetta digest --list` prints: the digest states are `sent`, `queued`, `seeded`,
  `never_reported` and `nothing_to_report` (operator, 2026-12-15). It is given for a
  finished run, and `null` for any other run, because the classification covers
  finished runs only. `polls` counts the run's polls
  by outcome, always with `ok`, `partial`, `empty` and `error`, zero included.
  `first_seen` and `workable` count the postings the run saw first.
- **`run ID`.** `snapshot` is `progress.snapshot` as it stands: `outcomes` holds only
  the outcomes that occurred, and `events` holds the run's last 12 events. `polls` lists
  every poll of the run, `error` and `partial` ones included, in the order the run made
  them.
- **`sources`.** It lists every source, by id. `has_adapter` is `false` when this build
  has no adapter for the source's platform. `polled` is `true` for a source every run
  polls: enabled, with its employer enabled, and verified. `silence` is `null` for a
  source not polled. Otherwise it is `{runs, last_ok_run, error, note, silent}`, from
  `run.silent_sources`, with `silent` `true` once `runs` reaches `silent_after`.
  `last_poll` is `{run_id, outcome, http_status, item_count, duration_ms, error, note}`,
  or `null` for a source never polled. `params` holds the stored parameters, `{}` when
  there are none. `unwatched` is `run.unwatched`: the enabled employers with no enabled,
  verified source. Each row also says what the gap leaves behind: `open_postings`
  (those with `closed_run` empty), `last_seen` (the date the newest run to have seen one
  of them started, or `null`), `last_polled` (the date of the latest poll of any of its
  sources, or `null`) and `gap` (`route switched off` when a source is verified but
  disabled, `never confirmed` otherwise).
- **`sources` `no_route`.** The no-route rule's account (ADR-0022): the employers with no
  route to poll that still hold open postings, and the batches it has ended. `pending`
  has one row per such employer, due or not, ordered by `display_name`: `employer_id`,
  `key`, `display_name`, `open_count`, `anchor_run` (the run its wait counts from),
  `last_seen`, `last_polled` (as in `unwatched`), `days` (the run days of notice so far)
  and `due` (`true` once `days` reaches `wait_days`). `batches` has one row per run and
  employer where the rule ended postings, newest run first, at most the 50 most recent:
  `run_id`, `employer_id`, `display_name`, `ended` (how many it ended) and
  `still_ended` (how many of those it still holds ended: a posting a later run reopened
  or closed in the ordinary way no longer counts). `due_total` is the open postings of
  the due employers, `without_route` the open postings of every pending employer,
  `wait_days` the run days of notice needed (28) and `limit` the most postings one run
  may end (750). On a database without the rule's tables, `pending` and `batches` are
  empty. A posting's `no_route` is `true` when the rule holds it ended, and `false` for
  an open posting and for one closed in the ordinary way. The account does not say
  whether the rule is switched on: `days` and `due` are computed the same either way,
  and the switch is `no_route.enabled` in the settings (the `config settings` verb); a
  bare boolean `no_route` is read as the switch too.
- **`source ID [--polls N]`.** `polls` is the source's latest polls, newest first.
- **`postings`.** The selection fields are `scope`, `state`, `q`, `employer`, `place`,
  `label`, `triage`, `skill`, `mode`, `age`, `unseen` and `first_run`, those of the web
  interface (`facets.Selection`). Each is given as an option of its own name,
  `--scope all`; a field taking several values is repeated, `--place A --place B`, and
  `--unseen` takes no value. `first_run` takes a run number: the postings first seen in
  that run (`--first_run 107`); over JSON it is an integer of 0 or more, and a boolean,
  a negative number, a number of 19 digits or more, or any text that is not made only
  of 1 to 18 digits is refused. With none given, the selection is the interface's
  default: `scope` `workable`, `state` `open`. `scope` is one of `workable`,
  `excluded`, `all`. `state` is one of `open`, `closed`, `all`. `mode` takes `remote`,
  `hybrid`, `onsite`.
  `age` takes `24h`, `3d`, `7d`, `30d`. `triage` takes a stage or `none`. A field or a
  value outside these is `bad_request`, never read as no filter. `selection` echoes the
  selection applied. `total` counts the whole selection, whatever the cursor. `labels`
  entries are `{kind, severity, value, explain, produced_by, rule_id}`.
- **`posting ID [--text]`.** `posting` has the shape of an entry of `postings`, whatever
  the selection. `text_origin` is `null` when no text is stored. `text` is present only
  with `--text`, and is `null` when no text is stored.
- **`raw`**, a posting's adapter payload, is in no answer. The posting's columns are
  read by name, never with `p.*`.
- **`outbox`.** The figures the web interface's `/health` reports (`outbox_state`), with
  every key present whatever the outbox's state. `runs` lists each queued digest, oldest
  run first, with `queued_hours`, its age by the file's time; `oldest_queued_hours` is the
  largest, `null` when nothing is queued. `stale` is `true` once that age reaches
  `stale_after_hours`. An outbox that cannot be listed answers `readable: false`, the
  reason in `error`, `queued` and `runs` `null`, and `stale: true`, as `/health` does. The
  database is not opened, but its file is looked at first, with `stat` only (the check
  the read-only open makes before opening): when it does not exist the answer is
  `database_missing`, and nothing is created. So a runtime directory that is missing or
  mapped to the wrong place is never answered as a healthy, empty outbox. This is the
  orchestrator's choice, 2026-12-15. An existing database with nothing queued answers
  `queued: 0`.
- **`outbox-show RUN`.** The queued digest's `subject` and `body`, as
  `vedetta outbox --show RUN` prints them. A run with nothing queued, existing or not,
  answers `not_found`. The database is not opened; a missing one answers
  `database_missing`, as for `outbox`, even when a digest is queued beside where it
  should be.
- **`digest-preview RUN`.** `subject`, a blank line, then `body` is exactly what
  `vedetta digest --run RUN --stdout` prints. The digest is rebuilt from the database and
  the configuration as they stand; nothing is queued, sent or marked. A run that does not
  exist answers `not_found`.
- **`config NAME [--example]`.** `NAME` outside `profile`, `watchlist`, `rules`,
  `settings` is `bad_request`. `text` is the live file's, or the shipped example's when
  there is no live file, and then `is_example` is `true`. With `--example` it is the
  shipped example's whatever exists. `digest` is the one the web interface shows and a
  save is checked against. The database is not opened.
- **`config-check NAME`.** `would_save` is whether the candidate passes the checks of the
  save path; with no digest to compare against, that is all the save refuses. When it is
  `false`, `error` gives the reason, as the web interface shows it, and `effect` is
  `null`. Otherwise `error` is `null` and `effect` is the web interface's Check, by file:
  for `profile`, `{kind, postings, before, after, moves, lost, lost_total, gained, gained_total}`;
  for `rules`, `{kind, postings, added, removed, changed, hits}`, each hit
  `{id, n, explain, state}`; for `settings`, `{kind, changes}`, each change
  `{key, was, now}`; for `watchlist`, `{kind}`. In `profile`, `before` and `after` count
  the open postings by location verdict, `moves` is a list of `[move, count]` pairs, and
  `lost` and `gained` are at most 8 examples, `lost_total` and `gained_total` the counts.
  Each entry of `lost` and `gained` is `{title, location, was, was_why, now, now_why}`:
  the posting's title and location, its verdict under the saved profile (`was`) and
  under the candidate (`now`), and what decided each (`was_why`, `now_why`, `null` when
  nothing did). In `settings`, `key` is a key path such as `digest.subject_prefix`, and
  `was` and `now` are its value in the saved file and in the candidate (`null` where it
  is absent); only keys holding a single value are compared.
  In `rules`, `n` counts the open postings whose title the new or changed rule matches.
  Nothing is saved. The database is opened only for `profile` and `rules`. `config`, and
  `config-check` for `settings` and `watchlist`, do not depend on the database: they
  neither open it nor look at its file, so a missing database does not stop them.
- **`dedupe-report`.** `pairs` is every pair `vedetta dedupe --apply` would fold: `drop_id`
  would be linked to `keep_id` and closed against `closed_run`, the latest run. With no
  run, `closed_run` is `null` and `--apply` refuses. Nothing is deleted by `--apply`
  either.
- **`backfill-report`.** The report of `vedetta backfill-text`, without `--apply`:
  `with_text` is the number of texts `--apply` would store. `by_platform` maps each
  platform (`unknown` when no sighting names one) to `{with_text, without_text, unreadable}`.
- **`check`.** `ok` is `true` when the database holds objects (`objects`, counted in
  `sqlite_master`) and `PRAGMA quick_check` answers `ok` (`quick_check`, its first line).
  These are `vedetta check`'s queries and answer. A database that fails the check is
  still an answer, `ok: true` in the envelope and `ok: false` in `data`. `check` does not
  call `db.check`, which answers a missing file and an empty one alike with a `reason`
  and lets a file that is not a database raise; it opens through the same read-only open
  as every other read, so a missing file is `database_missing` and one that is not a
  database is `database_unreadable`.
  An empty (0-byte) file answers `ok: false, objects: 0`, where `vedetta check` answers
  with a `reason`.
- **An id that does not exist** (`run`, `source`, `posting`) answers `not_found`: exit 1,
  `retry` `never` (section 4).

## 7. Formats and limits

- Timestamps are UTC ISO-8601. Ids are integers.
- Pagination uses a cursor: `--before ID` returns what comes before that id.
- Answers are capped in size. A cut answer carries `truncated: true`. Where the cap is set
  is open (section 12).
- **Concurrency.** One call in flight per caller. A minimum interval between reads per
  caller. At most **one database read in flight across the whole host**, whatever the
  caller. That last limit exists because alternating read-only and read-write opens made
  the read-write ones stall too, and the interface opens read-write on every page
  (changelog, 2026-12-10). Whether a read that meets another one waits or is refused
  `busy`, and whether the interval is also applied across the host, is open.
- **Timeout.** The gate's read timeout is set well above the measured stall of about 5 s.
  Where it is set is open.

## 8. What makes a read unable to write production

A database read is a short-lived process in its own container, with one database
connection. No read runs in the interface's process, and nothing builds or keeps a second
copy of the database. Bulk reading belongs on a copy (Phase 2).

1. **The connection.** Only SQLite opens the file, with `mode=ro`, and the connection sets
   `PRAGMA query_only`. `db.connect` is not used on the read path: it creates the
   directory and the file and migrates the schema (`db.py:402-411`). A missing database is
   `database_missing`, and nothing is created. A write through the connection fails, and
   the tests of `vedetta/api/core.py` check that.
2. **The container.** Every read container runs with `--network none`, `--read-only`,
   `--cap-drop ALL`, uid 1000, the image selected by ID, and the configuration mounted
   read-only. The gate's tests will check each of these once the gate is built.
3. **No plain open.** Nothing on the read path opens the database, its `-wal` or its `-shm`
   other than through SQLite. Closing any descriptor on the file drops every SQLite lock
   the process holds on it (`vedetta/web/health.py`, module docstring). The `health` verb
   reads the `-wal`'s size with `stat`. An open-watcher built like the one in
   `tests/test_health.py` enforces this on every platform. It is not skipped anywhere.
4. **Not the mount.** Whether the runtime directory can be mounted read-only is measured on a coherent
   copy before the installation. The expectation is that it cannot, which is an
   inference and not a measurement: a writer that closes last removes `-wal` and `-shm`,
   so a reader is often the first connection and must create `-shm`. If that measurement rules the
   read-only mount out, the runtime is mounted read-write. **"A read cannot write
   production" then rests on `mode=ro`, `PRAGMA query_only` and `--network none`, not on
   the mount.**

**The stall is paid, visibly.** A read may meet the stall measured on 2026-12-10 on its
first query: about 5 s, in 4 of 133 opens on a coherent copy on the production file
system (changelog). `elapsed_ms` shows it.

**No container the gate starts has a name containing `vedetta-run`.** The scheduled
wrapper exits 0 with only a log line when a container of that name is up
(`run-vedetta.sh:98-102`), which would be a silent missed day. With no such name, a clash
meets the run lock instead, which fails loudly. The gate's tests will check this as a property over every
verb the gate knows.

**What Phase 1 does not claim.** Phases 1 and 2 enforce nothing against an agent that
holds the person's credentials. They may ship before the agent's separate environment
exists (ADR-0021, E2). Until then the ledger is complete only for calls that go through
the gate.

## 9. The ledger

- **Format.** Append-only JSON Lines, one file per month, in a directory owned by root
  with mode 700. It is outside every container's mounts and outside the database.
- **Every call is recorded**, refused calls included, with: `seq`, `at`, `caller`, the
  entry point, the version, the verb, the target, the validated arguments,
  `payload_sha256`, the outcome code and `elapsed_ms`.
- **Chained.** Each record carries the hash of the previous one, so a damaged or reordered
  record can be detected. Whether a chain that does not verify makes the gate refuse calls
  is open.
- **Fails closed.** If the ledger cannot be written, every call is refused.
- **Agents read it** through `ledger`, and only their own records.
- **It is not in the database.** That keeps the schema unchanged. The price is two records
  to correlate, which from Phase 3 the run trigger `agent:<id>` and the lock owner
  `cli:agent:<id>` link.

## 10. The repository and the installation

**In this repository** (generic, with invented names and `.invalid` hosts):

- `vedetta/api/`, inside the image;
- `ops/vedetta_ops.py`, the gate. From Phase 3 it is also the person's entry point and the
  job supervisor. Standard library only, run on the host's Python 3.11 or later. It is not
  in the image, since only `vedetta*` is packaged (`pyproject.toml:28-29`). This follows
  the precedent of `run-vedetta.sh`;
- `ops/gate-shim` and `ops/manifest.example.json`;
- this document and ADR-0021.

An installation section giving the authorized-keys and sudo lines with invented names is
also to be added to the repository. It is not written yet.

**In the installation, outside the repository:**

- the manifest: the roots, the copies and captures areas, the production image tag, the
  interface's loopback address, the scheduled start and the window before it, the persons,
  the agents, the caps, the proposal lifetime, the map from operation to script, and the
  protected branches;
- the keys and the sudo rules;
- the installed gate, owned by root. A deploy never updates it. The person reinstalls it
  by hand after reviewing a change under `ops/`;
- the ledger, and the copies and captures areas;
- the deploy, rollback, snapshot, image-build and publish scripts, and the publication
  audit's deny-list;
- the network's access rules.

**The Phase 1 parameters of the manifest**, named here with no value:

- the production root;
- the production image tag;
- the interface's loopback address, for `health`;
- the agents, each with its key, its name and its classes;
- the minimum interval between reads per caller, fixed after the latency through the installed
  gate is measured.

The gate refuses to start on a manifest whose copies area and production root overlap.
Whether the read timeout and the answer-size cap are parameters here or constants in the
code is open.

## 11. What later phases add

Nothing in this section is built, nor part of Phase 1. It is listed so that the contract
leaves room for it. Each addition is a new verb, a new error use or a new target kind
within `v1`, which section 2 allows.

- **Phase 2, copies and trials.** Targets `copy:<id>`. `copy-create`, or
  `copy-create --fresh` with a watchlist on stdin. On the caller's own copies: `config-save`,
  `init`, `relabel`, `dedupe-apply`, `backfill-apply`, `digest-preview`, and
  `replay SET [--guard]`. Networked trials on a copy: `run [--record] [--seed]` and
  `reread [--apply] [--limit N]`. Each is free within the caller's daily cap and runs
  while a separate container holds production's run lock as `agent:<caller>:copy:<id>`.
  Every copy `run` and digest carries `--stdout`. The gate-side read `copies`.
- **Phase 3, confirmation.** `propose <verb> ...` freezes an action and hashes it. A person
  confirms it in a terminal on the host, through an entry point the gate's account cannot
  reach. The caller grammar never has `confirm`. The gate-side read `status ID`.
  `copy-drop` is proposed, never called directly.
- **Phase 4, operations.** `snapshot`, `image-build`, `deploy`, `rollback` and `publish`,
  through the installation's scripts. The gate-side reads `deployed` and `snapshots`. The
  contract those scripts obey is written into this document when Phase 4 is built.

## 12. Not fixed yet

Each point is decided when the work that depends on it is done. Until then this document
does not choose.

1. **A read that meets another one in flight** across the host: does it wait (up to the
   read timeout) or get refused `busy`? Is the minimum interval between reads also applied
   across the host? Needed when the gate is built. Today a transient
   `database is locked` from SQLite answers `database_unreadable`; separating it into
   `busy` is decided with this point (operator, 2026-12-15).
2. **The read timeout and the answer-size cap:** code constants or manifest parameters?
   Needed when the gate is built.
3. **A ledger chain that does not verify:** does the gate refuse calls? (An unwritable
   ledger refuses them either way.) Needed when the gate is built.
4. **The mapping from code to exit status and `retry`** beyond the cells filled in section
   4, and which code each refusal of the gate's grammar answers (a hostile token, oversized
   stdin). Also open: which code the second call of the same caller receives, and which a
   call made before the minimum interval has passed. Set when the mapping and the gate are built, then
   recorded in section 4.
5. **The exit status of `lock_lost`.** The exit codes of this contract stop at 3, but the
   command line itself exits 4 for a lock lost during an action (`cli.py:119-129`).
   Whether the gate passes that 4 on, with `lock_lost`, is not fixed. No Phase 1 verb can
   lose the lock. Needed before Phase 3.
6. **`interface_down`.** It is in the list, but no verb is described as answering it. An
   interface that does not answer shows inside `health`'s answer.
7. **`image_id` on the gate-side verbs** (`lock`, `health`, `ledger`), which start no
   container.
8. **Who fills which field of the envelope.** Decided (operator, 2026-12-15), and
   recorded in section 3: the in-image command puts `null` in `seq`, `caller`,
   `gate_version` and `image_id` and fills the rest, `elapsed_ms` measured inside it; the
   gate replaces its four fields and may replace `elapsed_ms` with its own total. The
   gate's side is built with the gate.
9. **The answer to a call refused because the ledger cannot be written.** No `seq` exists
   for it.
10. **How a call names a target** once copies exist, and whether a call that names none
    still means `prod`. Needed by Phase 2.
11. **The size limit on stdin** for verbs that read it (`config-check`, later
    `config-save` and `copy-create --fresh`).
12. **The keys of `data` for the verbs not built yet:** the gate's `lock`, `health`,
    `ledger`. Fixed by their tests, then recorded in section 6. Section 6 now
    records the keys of every read verb inside the image, the selection fields of `postings`, and the
    default and largest `--limit`.
13. **Where the `deprecated` field sits** in an answer. No key is deprecated in `v1`, which
    is still being built.

The other open points concern later phases or the host, and are listed in ADR-0021.
