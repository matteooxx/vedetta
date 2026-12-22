# ADR-0008 — One digest per day, at a fixed hour

**Date:** 2026-10-06
**Status:** Accepted

## Context

The operator asked to be notified by email when new postings appear. How often is
a product decision, not a technical one.

## Options considered

**A daily digest at a fixed hour.** Chosen.

**A digest plus immediate mail for a priority set of employers.** Rejected for now,
but only for now: it is a small addition once the digest exists, and it answers a
real case. It was not taken in the first release because it adds a category to
maintain before there is any evidence that a day of delay has cost anything.

**Immediate mail for every new posting.** Rejected. With 51 employers this is the
most direct route to the notifications being muted within a month.

**Weekly.** Rejected: on competitive postings a week is material.

## Decision

One email per day, at a fixed hour, containing everything new since the previous
run. The first run after a watchlist change seeds silently and sends nothing.

Structure follows the false-negative principle: strongest matches first, then
everything else from watched employers below them — present, not hidden.

## Why

Postings are not perishable on an hourly scale. Attention is. A notifier that
arrives too often gets silenced, and a silenced notifier has failed completely,
whereas a notifier that arrives a few hours late has failed hardly at all.

A fixed hour also makes absence meaningful: if the mail does not arrive, something
is wrong, and that is itself a health signal.

## Consequences

- The digest has to be worth opening every day even when nothing exciting is in it,
  which puts real weight on how it is laid out.
- A day with no new postings still sends a short mail rather than nothing, so that
  silence keeps meaning failure rather than quiet.
- The hour is not yet chosen. It is an open item.

## Amendment

**2026-12-22.** "Seeds silently and sends nothing" holds only for a run on which every
source seeded: each one's poll answered and its postings were recorded. A first poll
that fails, or answers with nothing, seeds nothing. The source stays seeding, so its
first poll that does answer is still recorded silently, and the run is mailed with the
failure in its health section, because a new installation whose every first poll failed
was otherwise a silent "seeding" run every day. The postings of the sources that did
seed on such a run are still reported as seeded, not as news. Only the decision to send
is taken after the polls: the run's stored `seeding` flag keeps its meaning, every source
was seeding when the run started, which is what a later rebuild of its digest reads.

**2026-12-22, later.** The stored flag alone does not tell a later rebuild which postings
were seeded: a run that polled the sources already watched plus one just added stores 0,
and the new source's postings were still kept out of its digest. A rebuild
(`vedetta digest --run N`) and the digest states (`vedetta digest --list`) now decide
per source, as the run did: a source was seeding on run N when it has no sighting from
an earlier run, or when the flag is 1; a posting is seeded when the source whose poll
created it was seeding; and a rebuilt run is a seeding run, not sent, only when every
source polled was seeding and recorded a posting on it.
The state "seeded, by design" of `vedetta digest --list` is still read from the stored
flag alone (backlog D45).
