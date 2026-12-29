# ADR-0024 — A polled source the watchlist file no longer mentions is named every day, and nothing is switched off

**Date:** 2026-12-29
**Status:** Proposed. Built on 2026-12-29, not deployed, not yet accepted by the operator.
Code is cited by function and file rather than by line, because the lines move with the
change that adds it; the base is commit 281900b.

## Context

The watchlist file is the source of truth for what is watched, and the sync that pushes
it into the database only inserts and updates (`sync_watchlist` in `vedetta/config.py`).
Deleting an employer or a source from the file therefore changes nothing in the
database: the row stays enabled and verified, and every run still polls it
(`verified_sources` in `vedetta/run.py`). Nothing said so. The file and the polls
disagreed in silence, and a reader who deleted an entry to stop it had every reason to
think it stopped.

The same holds for a damaged file. A watchlist truncated or emptied by mistake still
syncs, writes nothing, and the run polls exactly what it polled the day before.

ADR-0022 declared the case: an employer whose source was removed from the file is not
off route, because its source is still enabled and still polled, so the no-route rule
never ends its postings.

## Decision

1. `run.unlisted(conn, watchlist)` returns every row of the polling selection whose
   (employer key, platform, identifier) the file does not mention. It has no selection
   of its own: it calls `verified_sources`, so the enabled-and-verified rule is the one
   the polls use. Each row says which is missing, the employer or only this source.
   Rows are sorted by employer name ignoring case, then platform, then identifier.
2. The file is read the way the sync reads it, rule for rule: the key is
   `entry.get("key")` and a falsy one is skipped, a source without a platform or an
   identifier is skipped, and the identifier is `str(identifier)`. The key and the
   platform go into TEXT columns as written, where SQLite turns a number into text; the
   comparison turns them into text by the same rule, by asking SQLite, so a key that YAML
   reads as a number compares with what the sync stored. An entry with `enabled: false`
   is in the file.
3. Only scalars are compared. A key, a platform or an identifier counts only when it
   is a string, an integer (a boolean included), a real, a date (a timestamp included)
   or binary data, and that is tested before anything else touches the value. Anything
   else, a list, a mapping, a set or any other object, is never turned into text, never
   handed to SQLite and never tested for truth, and it mentions nothing: a key that is
   not a scalar takes its entry's sources with it, and a platform or an identifier that
   is not one leaves out its source. Converting such a value has no bound: a YAML
   alias chain loads cheaply, but its text doubles at every level.
   Accepted consequence: the sync stores a container identifier as its text, so the
   row it writes from one is not mentioned by its own file and is listed every day.
   The error falls towards listing, never towards hiding a row.
4. It never raises on a watchlist of any shape, whatever value `yaml.safe_load` put in
   it. A run reaches it only after the sync has accepted the file. The dashboard reads
   the file without a sync, and there a shape the sync would refuse mentions nothing,
   as does a scalar key or platform SQLite cannot bind: an integer beyond 64 bits, or
   a string UTF-8 cannot encode, such as a lone surrogate. A key that cannot be bound
   takes its entry's sources with it. An identifier that is an integer too long to
   write as text (more than 4300 digits, which `str` refuses) mentions nothing either:
   the sync could not have stored it. Only those failures are read as "mentions
   nothing"; any other error in the conversion, of the key, the platform or the
   identifier, and any failure of the polling selection, propagates.
5. The run calls it before any poll and puts the rows in its report with the name of the
   watchlist file read (`watchlist.example.yaml` when there is no `watchlist.yaml`). The
   call is not guarded. A failure stops the run before anything is recorded, and the
   runner mails the failure. A guard would show a broken check as an empty list, which
   cannot be told from "nothing missing".
6. The digest shows the rows after NOT WATCHED, under "STILL POLLED, NOT IN THE
   WATCHLIST FILE (read: <file>)", one line each, closed by a note that deleting an
   entry switches nothing off and that `enabled: false` stops one. The subject carries
   "N polled, not in watchlist file", N counting sources, right after the failing
   sources. With nothing missing, neither appears and the digest is byte for byte what
   it was.
7. `run.unwatched` takes the watchlist as an option. Given it, an employer whose key the
   file does not mention has ", not in the watchlist file" added to its gap. The run and
   the dashboard pass it; the API does not, and its answers are unchanged.
8. The dashboard shows the same rows in a table of its own after "Not watched", with the
   same sentence and the file read. The Sources page tags each such row "not in the
   watchlist file". Neither offers a control.
9. A rebuilt digest carries an empty list, as it does for NOT WATCHED: the file of today
   says nothing about a past run.
10. Nothing writes `source.enabled` or `employer.enabled`. The sync stays as it is.

## Why

Switching off what the file no longer names would make a truncated file, or the
shipped example synced over a populated database, switch off every source at once,
silently, on the morning's run. Reporting costs one block of text a day until the file
is put right, and it cannot lose a posting. The reader who meant to stop a source has
one line to write, `enabled: false`, which the sync already honours.

## Consequences

- After a deletion, or a damaged file, the subject bit and the block appear every day,
  with the dashboard table and the Sources tag, until the file names the row again or
  carries it with `enabled: false`.
- ADR-0022's declared case stands: an employer whose source was removed from the file is
  still polled, so it is never off route, and the no-route rule never ends its postings.
  What changes is that it is now named.
- A file that changes the case of a platform, or moves a source under another employer,
  makes the sync add a row; the old row is still polled and is listed.
- Guarding against the example watchlist being synced into a populated database is
  recorded in the backlog (D50), not built.

## What is not proven

The tests are in `tests/test_unlisted.py`, with mutants in `tests/mutations/unlisted.toml`.
Known limits:

- Every family of value `yaml.safe_load` produces (a lone surrogate, a high or a low one,
  or one inside a string, a string with a NUL, an integer beyond 64 bits, an integer too
  long to write as text, nan and inf, a date, a timestamp, binary data, a list, a
  mapping, a set, null) is proven, as a key, a platform and an identifier, to raise
  nothing in `unlisted`, in `unwatched` and on the dashboard and the Sources page, and to
  hide no row the file does not name. So is an alias chain 22 levels deep; no time is
  asserted, and a deeper chain is not tried.
- That a container is never converted is proven with a list, a mapping and a set whose
  text, repr, truth, length, iteration and hash all raise, at each of the three places.
  Other container types are covered by the same type test, not by a test of their own.
- That a file synced as it is lists nothing is proven for every scalar the sync
  accepts: a string, an integer, a boolean, a real, a date, a timestamp and binary data,
  each as a key, a platform and an identifier. That a container identifier the sync
  stored is listed is proven for a short list and a short mapping.
- The file side is read one entry and one source at a time, as the sync reads it, so
  the time grows with the number of entries times their sources after YAML aliases are
  followed, not with the size of the file's text. A file that repeats one aliased entry
  and one aliased list of sources thousands of times makes the dashboard and the Sources
  page slow: measured at 2000 by 2000, a file of about 20 KB, about ten seconds for the
  dashboard and five for the Sources page. Nothing is listed wrongly and nothing raises.
  No test bounds that time.
- A date or a timestamp is bound through the default adapters of Python's `sqlite3`,
  deprecated since Python 3.12: each binding emits a DeprecationWarning, which raises
  only where warnings are made errors, in the sync as here. Once the adapters are gone,
  binding one raises `sqlite3.ProgrammingError`, which is caught.
- The run's call is proven on platforms with no adapter in this build, whose polls fail
  without reaching anybody; the block does not depend on how a poll went.
