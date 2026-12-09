# ADR-0019 — Per-source identification: honest by default, a browser string only where a source names it, and always on the record

**Date:** 2026-12-07
**Status:** Accepted. Built; **enabled on no source**; deployed 2026-12-09.
**Operator instruction:** make it possible for a named source to present itself as a
web browser, without changing how the other sources are read, and without the change
ever being silent.

## Context

Every request the adapters send has carried one User-Agent,
`vedetta/0.1 (self-hosted personal job-posting monitor; requests sent one at a time)`
(`vedetta/adapters/base.py`). It is not a library default: it names the program and
its purpose. Some sources refuse requests, and the operator asked for the means to
send a browser's User-Agent to a source chosen by name.

What this change is **not**, stated first because it is the easiest thing to misread:

- **It is not the remedy for any source refused today.** For the three sources refused
  with HTTP 429, the record already measures the refusal as per address: from a
  different address all 35 sources answer `ok`, so the client's identity "is not the
  discriminator" and the User-Agent "would not have helped" (the improvements backlog,
  under D16; the changelog entry of 2026-11-30). Nothing here is expected to change
  that. No measurement in this repository shows a browser User-Agent opening any
  source. This is a capability built ahead of a case that would use it, by the
  operator's decision, and it is recorded as such.
- **It is not an evasion of a fingerprint.** The TLS handshake, the HTTP version and
  every other header stay the Python client's. A filter that checks for a real
  browser is not passed by this, and nothing here tries to pass it.

## Decision

**A closed set of named profiles in code, chosen per source with `identify_as` in the
watchlist.** The default stays the honest string, unchanged, for every source that
names nothing.

| `identify_as` | What is sent as the User-Agent |
| --- | --- |
| absent, or `vedetta` | the project's own string, as before |
| `browser-vedetta` | a current Chrome string **with** vedetta's product token (`vedetta/0.1`) appended |
| `browser` | the bare current Chrome string |

`browser-vedetta` still says who is calling, so it is the one to try first. The
browser string is dated in its comment (copied 2026-12-07, Chrome 158, Windows) and
refreshing it is a release.

The choices, each with its price:

**C1. Strings in code, the choice in configuration.** ADR-0013's split: how to talk to
a platform is mechanism, which employer gets it is the case. The alternative, a free
string in the watchlist, was rejected because the run path never validates the
watchlist, so a hand-edited string would reach the wire unchecked. *Price:* the
browser string ages, and a refresh is a release.

**C2. A profile changes the User-Agent and nothing else.** Not `Accept`, not the
redirects, not the proxy settings. A profile that needed another header would be a
different decision. *Price:* it will not pass a filter that checks the request is
consistent with a real browser.

**C3. `identify(source)` plus state on the adapter, not an argument to `client()`.**
`identify(source)` is the first statement of every `fetch`, and `client()` refuses to
build a client if it was not called: forgetting it fails the poll loudly instead of
sending as the default. An adapter is built fresh for every source, at every place one
is built, so the state cannot outlive its source. A changed `client` signature would
have broken eleven stand-ins in the test suite that replace `client` with a callable
taking no arguments. There are **five** places a client is built: the four adapters'
`fetch`, and the re-read command, which builds one outside any `fetch` and so chooses
the profile itself. *Price:* an attribute on the instance; a test proves it does not
leak from one source to the next in a run.

**C4. Declared once, on the base adapter's `params`.** Every adapter reads it, and an
adapter with parameters of its own adds them to the base's set. That gives, with no new
storage and no migration, validation of the key, storage in `source.params`, removal
on the next sync when the line is deleted, and the existing end-to-end test of every
declared parameter through save, sync, run and `fetch`.

**C5. Visible where it happens.** `client()` writes one note per poll for any profile
other than the default, naming the profile and the exact string sent — and nothing
else; it does not say "not as vedetta", which would be false for `browser-vedetta`.
Because the same line builds the headers and the note, the record and the wire cannot
disagree. The note reaches `source_poll.note` on success, on refusal and on a crash,
and from there the digest and a digest rebuilt later. The sources page shows the
profile name, flagged. The re-read command, which records no poll, prints it in its
report. The dashboard shows a poll's note only when the poll has no error; that was
left as it is. *Price:* one NOTE line a day per source that uses a profile, which is
the kind of recurring line a reader learns to skip.

**C6. An unknown name is refused, never read as the default.** Refused when the
watchlist is saved, naming the valid names, and refused again when a poll starts,
because a watchlist edited by hand is not validated on the run path. Nothing is sent
under an unknown name.

**C7. No global switch.** Reversal is per source, by deleting the line (the next sync
clears the stored value); globally, by deleting every such line or rolling back the
release. A switch in settings would be a second place that can disagree with the
watchlist.

**Not built, on purpose:** a free-form User-Agent in configuration; a counter of
requests per poll; the full string on the sources page; any change to the dashboard;
a headless browser, TLS impersonation, proxies or Tor; any runtime reading of
`robots.txt` `Disallow`. No request is added and no frequency changes.

## Terms, convention and law — kept apart

Three different questions, and an answer to one is not an answer to another. This is
not legal advice.

- **Against a site's terms.** Careers sites and hiring platforms often publish terms
  about automated access, and some about misrepresenting identity. None has been read
  for this decision. Honest polling may already conflict with such a clause where one
  exists; a browser string adds the misrepresentation element. Whether terms bind a
  visitor who never accepted them is not settled here.
- **Against a convention.** The convention at stake is the **User-Agent** one: that
  the field identifies the software making the request. A browser profile goes against
  it. On `robots.txt`: the project claims robots compliance for **no** source, as the
  README already says, and no code evaluates `Disallow`, which is unchanged. By
  convention the group that applies to vedetta is the one named by its own token,
  whatever User-Agent it sends; `browser-vedetta` keeps that token in what it sends and
  `browser` does not. The code chooses no group, because it evaluates no rule in the
  file — the sitemap adapter reads `robots.txt` only for its `Sitemap:` lines, and the
  other three adapters do not fetch it. The relevant RFCs are deliberately not cited:
  their text was not read for this decision.
- **Against a law.** Not something this record can answer. Public adverts, no
  credential, personal use and a low volume **reduce the scale** of the activity; they
  do **not** establish permission.

Two facts that are not technical. **The sites are potential employers**, and a public
repository saying what was done is attributable to the person who did it. And **a 403
is not retried**: a source refused while carrying a profile does not come back on its
own; someone has to notice and change it.

## Consequences and risks carried

- **A different listing served to a browser User-Agent could close postings.**
  `close_missing` closes only on an `ok` poll, so an empty answer closes nothing; but a
  listing that is different and not empty would retire adverts. This is the risk
  nearest to a posting disappearing in silence, and the identity note on the same poll
  is what points at the cause.
- A filter that tightens afterwards stops a source that had worked; a dated browser
  string becomes a signature of its own; a site may serve different content rather
  than refusing.
- **The Sample button uses the source's profile and records nothing**: it discards the
  adapter's notes, and on Workday it runs with no detail budget, so it reads every
  advert. Do not use Sample on a source that carries a profile.
- **A refusal that becomes a success lets the normal walk run**: up to 40 listing pages
  and up to 150 adverts on a Workday poll, more on a source's first read. That is the
  existing cadence; this change adds no request and no cap.
- A future HTTP path outside the adapter registry would not go through `identify`.
- The adapter client's `trust_env` is left as it is.

## Activation

Not part of this decision's build, and never an agent's step. Before a source carries a
profile, the operator reads its `robots.txt` and public terms by hand and keeps the
result in private notes, never in this repository (ADR-0013), calling an unreadable
file unknown and never permitted; enables one source and one profile at a time,
`browser-vedetta` before `browser`; writes the prediction for the first run before it
starts; deploys it on its own; and records the reason in that source's
`verified_note`. Whether a source opened is read from its next scheduled poll, and
"opened" means the listing walk completed, not that the first request answered.
