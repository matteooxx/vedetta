# ADR-0018 — An optional AI review, on a page of its own

**Date:** 2026-11-30
**Status:** Accepted. Built, **deployed 2026-12-21, switched off**: off unless
`config/review.yaml` exists and switches it on, and in production it does not exist.
Amended 2026-12-01 (A1-A6), 2026-12-15 (A7) and
2026-12-20 (A8), below.
**Amends:** ADR-0006, ADR-0014

**Context.** ADR-0006 and ADR-0014 forbid a model's verdict because the one documented
failure in this workflow came from trusting a filter. The operator wants a model's
opinion as an addition. Nothing has shown those records wrong. What changes is where a
verdict may live and what it may touch.

**Decision.** A model may mark a workable posting against criteria the reader wrote. The
application may add those marks into a score and a recommendation, **whose
recommendations appear on one page only; other pages may show the worker's status, never
a score or a recommendation.** It is off by default. **The call is made by a thread of the
interface process, never by the run.**

**The boundary.**
*Permitted:* a score and recommendation computed by visible arithmetic from marks, each
shown with the words of the advert it rests on.
*Still forbidden:* a model deciding what is workable; a score or recommendation that
orders, filters, folds, labels or annotates the postings list, the digest or any other
page; a "not recommended" with no verified quotation; a model writing a triage decision;
any claim that the score is validated.

**Marks are not labels.** They are never written to the `label` table, never produced by
a rule, and never seen by `relabel`. ADR-0012's labelling rule is unchanged by this.

**Guarantees, each held by a test or at run time.**
G1. Nothing the run, digest, facets or labels import reaches `vedetta.review`.
G2. The review's connection cannot write any table but its own **three**.
G3. The postings page and the digest are byte-identical with no reviews, all-zero
reviews and all-hundred reviews, the navigation link excepted.
G4. Every open workable posting is on the review page exactly once, whatever its score.
G5. A posting not reviewed, or whose review failed, is never shown as not recommended.
G6. **The rule, defined here in full so that this document needs no other.** Each
criterion carries a positive weight and one mark: `met` = 1, `partly` = ½, `unstated` =
½, `not_met` = 0. A mark is **unsupported** when the quotation the model gave for it was
not found in the advert as sent; an unsupported mark is valued as `unstated` and is never
treated as verified. The score is `100 × Σ weight·value / Σ weight`, and the threshold is
on that same 0 to 100 scale. The **ceiling** is that same figure computed with every
unstated or unsupported mark valued at 1 and every verified mark at its own value. A
posting is "not recommended" **if and only if** a verified `not_met` mark exists **and**
either that criterion is declared `must` or the ceiling is below the threshold, compared
**before rounding**. **Everything else, once reviewed, is recommended.** A bare score
never decides this.
G7. Outbound text is the instructions, the reader's brief and criteria, and the advert
block of **title, location and the stored text**. Nothing else.
G8. The scheduled run needs neither the network nor the credential this uses.
G9. No database transaction is open while a model call is in flight, so a review can
never make a run fail by holding the database.
G10. `/postings` and `/health` answer 200 in a process where `vedetta.review` cannot be
imported at all.

**Credential.** ADR-0006 closed this with "none". It is now: none by default, and one if
the reader chooses a hosted provider. It lives in the environment, pinned to one host,
never in a file the interface edits. The no-credential sentences in `vedetta/digest/` and
in `prompt.md` speak of the mail path and remain true of it; this decision changes only
the AI review's own credential.

**What this does not claim.** A verified quote proves the words are in the advert, not
that they justify the mark. Nothing here is validated against the reader's own
decisions.

---

## Amendments made while it was built (2026-12-01)

Appended, never edited in place once published: this document is the record of what was
decided, and a record rewritten each time it goes stale is no record. Each note says what
the decision says, what is true of the code, and how that was established.

**A1. "The call is made by a thread of the interface process, never by the run" — the
second half holds, the first is no longer the whole truth.** `vedetta ai-review --probe`
sends one fixed request and `vedetta ai-review --drain --limit N` works the queue in the
foreground, both in a command-line process with no interface running. The clause that
carries the decision's weight — **never by the run** — is unchanged, and G8 is still
held by its test: a run and its dispatch complete, with the same digest body, while a
review is in flight. Read the sentence as *never by the run, and never automatically
except by that thread*; a person at a terminal is the other caller.

**A2. The attempt rule, which this document did not state at all.** Written down now
because the boundary of what one posting can cost belongs in this decision: a posting is
retired after **three failures of the posting since its latest `ok` row**, counted
whatever the request hash. The rule first written down for the review was three
attempts *per `request_hash`*. Read literally, that handed a fresh three to any posting
whose criteria had been edited; built as the worst count over every hash, to prevent
that, it retired postings that had never failed twice on anything (a text changing three
times, failing once and succeeding once on each). The rule as built was compared against
an independent oracle over 120 generated scenarios: 11 diverge from the per-hash rule,
every one of them in the direction of **retiring a posting the old rule kept**. A
failure of the **endpoint** consumes no attempt at all, and neither does a cancellation.
A retired posting is no longer picked as a candidate by the automatic path, by the
review page's "Queue 25 older" button or by `vedetta ai-review --queue` or `--drain`;
the way back is A8.

**A3. `cancelled` is a terminal outcome that is not a failure, and it did not exist when
this was written.** Clearing a queue of attempts nobody has started writes it instead of
deleting the rows, so the record shows that the reader asked for twenty-five reviews and
then withdrew them. It costs the posting none of its three attempts and says nothing
about the endpoint; a posting whose only row is this one is `waiting` again. This is why
there is still no DELETE on `ai_review` — the question was reopened deliberately and
answered no, with four reasons recorded in `vedetta/review/store.py`.

**A4. The reply is bounded at 8,192 bytes, which this document does not mention; the
bound first proposed was 1 MB.** The bound exists because the reply is parsed in the
process that serves the pages, and the parser is quadratic in the number of `{` in the
reply: re-measured on 2026-12-01 by consuming `review/prompt._objects` over a body of
nothing but braces, 2,000 braces cost 0.078 s, 8,192 cost 1.32 s and 32,000 cost 132 s.

**And the cost of one reply at the cap is a range rather than a number, which two
independent measurements settled by disagreeing about it sixfold.** About **1.3 s for
the first such reply in a fresh process** and about **8.3 s from the third onwards in a
long-lived one** (8,192 braces five times in one process: 1.311, 1.276, 6.486, 8.449,
8.285 s) — a degradation that settles rather than drifting, cause most likely garbage
collection or heap fragmentation, reported and not modelled. The interface is a process
that lives for days, so the figure a reader suffers is the high one, while the figure
anybody measures casually is the low one. That is why the bound is not the whole defence:
`review/worker.py` records a reply with more than `MAX_BRACES` braces as unreadable
without parsing it. The figures in the comment in `providers.py` were the low end stated
as if it were the whole truth; that comment now carries both ends. No set of figures
justifies a megabyte. **Its consequence for the configuration** is a derived bound of
**2,560 output tokens** — 8,192 bytes less 512 of JSON envelope, at three characters a
token — above which a request is refused before it is sent, and, since 2026-12-01, when the
configuration is saved.

**A5. Three guarantees now have a limit written beside them, and none of the three is
weakened.** G6's arithmetic was verified line by line against `review/verdict.py` while
writing this note and is exactly as stated, the factor of 100 and the
compared-before-rounding clause included. G7's "nothing else" holds for the advert
block, but `provider.extra` is merged into the request body verbatim, so what the
operator writes there also leaves the machine — which is why `messages`, `system`,
`model` and `stream` are refused there outright, and why a credential anywhere in that
file is refused. The local-only check of `provider.hosted: false` has one limit that is
a property of the mechanism and not a defect to be fixed: the name is resolved again by
the HTTP client when it connects, so a name answering with a private address at the
check and a public one a moment later is not caught. That sentence is on the page, in
the README and in the refusal message, rather than in a comment.

**A6. What is still not claimed, unchanged and worth repeating.** No hosted endpoint has
ever been reached from this code: both hosted dialects are exercised against mocks only,
and no document in this repository says they work. Nothing here is validated against the
reader's own decisions. The measurement against a real model, the deployment and the
enabling had not happened when these notes were written.

---

## Amendment made before the review joined the main line (2026-12-15)

Decided before the review was merged, and written the same way as the notes above: what
is decided, and what is true of the code.

**A7. Off means off, and the daily cap is not a bound on spending.** The review is
optional, and an installation that never switches it on must see nothing change, except
that the review's three tables exist, empty, on every installation (they are created with
the schema): no new file, no new write, no extra database open on any request path, and
no thread.
`/health` keeps opening nothing on the database file. The paragraphs below say how that
is held, and correct one claim about spending that was too generous: that `limits.daily`
is the most postings reviewed in one day.

*What decides "off".* Whether `config/review.yaml` exists, read with a `stat` and without
importing `vedetta.review`. Only when the file exists are its settings loaded. The
example, `config/review.example.yaml`, does not count: with no `config/review.yaml` the
interface treats the review as off and starts no thread, whatever the example says. The
review's visible pieces exist only when the file exists **and** is either enabled or has
problems to report. The pieces are the navigation link, the dashboard line, the
Configuration tab, `GET` and `POST /config/review`, `GET /ai-review`,
`POST /ai-review/queue` and `POST /ai-review/clear`. Otherwise each of them is what an
installation without the feature has: no link, no line, no tab, and every one of those
URLs answers Flask's plain 404
(`abort(404)`), sent before any database open and any template render, and, when
`config/review.yaml` does not exist, before any import of the review (a file that exists has
to be loaded to say that it is off). A plain 404, and not a page saying that the review is
off, because every rendered page opens the database: `running_banner` in
`vedetta/web/app.py` asks it for a run in progress on every template. It is also how the
interface already answers a name it does not serve (`/config/<name>` for a file it does not
edit). The editor for `review.yaml` is one of those pieces, so it is not reachable while the
review is off: switching the review on is done on the host, by creating `config/review.yaml`
from the example, or by setting `enabled: true` in one that exists.

*`/health`.* The review adds nothing to it: the `health()` route in
`vedetta/web/app.py` and `vedetta/web/health.py` are as they were, and the request path
still opens nothing on the database file. A version that reported the review's state in
`/health` was built and dropped: it opened the database on every probe, before it asked
whether the review was switched on at all. G10 holds trivially. The price is that no
probe watches the review: a failing worker shows on the dashboard line, on the review
page and in the interface's log, and nowhere else.

*Clearing the queue while off.* Refused, with the same plain 404. No new write while the
review is off outranks a clear button that works whatever the configuration says, which
is what was first built. Rows queued before the review was switched off stay
`requested` and inert, since no worker runs to take them;
`vedetta ai-review --unqueue --apply` still clears them from the command line, because
it does not ask whether the review is enabled.

*The worker.* The interface starts the review's thread at start-up, and only if at that
moment `config/review.yaml` exists, can be used and is enabled; otherwise it starts
nothing, neither a thread nor a connection. Each cycle reads the settings before it
opens any connection, and never opens one while the database file does not exist, so
the worker cannot create the database. When a cycle finds the review switched off, an
attempt already in flight finishes and closes its own row; then the worker closes its
connection and returns, and writes nothing further, its cycle stamp in `ai_state`
included. Switching the review on, or repairing a file that could not be used, therefore
takes effect only when the interface is restarted. Until then the review page and the
dashboard line say "enabled, but no worker is running in this interface". A `running`
row left by a crash is closed by the next worker that starts enabled, and stays until
then.

*A call in flight cannot be recalled.* Switching the review off does not recall a model
call already sent: the request has left the machine, the attempt runs to its end, its
row is closed with whatever came back, and whatever the call cost is spent. What
switching off guarantees is that the thread starts no new call: it stops after the
attempt in flight. A foreground `vedetta ai-review --drain --limit N` is not the thread:
it reads `review.yaml` once, when it starts, so switching the review off does not stop
it, and it works up to its N unless something else holds it back.

*The `run.lock` age.* While `run.lock` exists no review starts, and the review says why.
It used to judge the lock's age by `started_at` alone, so a run longer than thirty
minutes, refreshing its lock every minute as `vedetta/runlock.py` does, was reported as
a process that "has probably died". `vedetta/review/worker.py` now judges the age as
`vedetta/runlock.py` judges staleness: by the holder's last sign of life, `refreshed_at`
when the lock has one and `started_at` otherwise, against thirty minutes, the same
figure as `runlock.STALE_AFTER`. Only the words change: a live lock and a stale one both
hold every review back, as they did before. `vedetta/runlock.py` is unchanged.

*What the review can spend.* The daily cap, `limits.daily`, bounds the **automatic
path only**. It charges the attempts the thread starts on its own (trigger `new`) that
reached a model on that UTC day; an attempt in flight is charged, while a failure of
the endpoint, a queued row and a cancelled one are not. It does not bound what a person
asks for. The review page's "Queue 25 older" button queues 25 postings per press with
the trigger `backlog`, which the cap does not charge; a person's queued rows are worked
even when the day's automatic budget is spent; and `vedetta ai-review --drain --limit N`
is bounded by its N, not by the cap. One command is outside every bound:
`vedetta ai-review --probe` sends one fixed request each time a person runs it, and it
writes no row, so no count on the page shows it. So **the daily cap is not a bound on
what the review spends.** What bounds it is the number of open workable postings with no
`ok` review of their current text (a posting whose stored text changes is one of them
again), plus the retries each may take before it is retired (A2), plus one request for
each probe, which is bounded only by how often somebody asks. A8 adds one term.

*Who may spend it is not decided.* The interface has no login, so anyone who can reach
the review page can press the Queue button, once for every 25 postings left. Whether
that is acceptable, and what access the page needs if it is not, is decided when the
review is first switched on; until then it is an open point, and switching the review on
exposes that spend to whoever can reach the interface.
Whoever can reach the interface can also edit `review.yaml` in the browser, `provider.url`
included. With no key configured, the adverts and the brief then go to that address; with
a key, the pin refuses to send anything. This is part of the access decision taken when
the review is first switched on.

---

## Amendment made before this record was first published (2026-12-20)

Decided before this record was first published, and written the same way as the notes
above: what is decided, and what is true of the code.

**A8. A retired posting can be tried again, by a person, one posting at a time.** A2
retires a posting from every path that picks candidates. The way back is a "Try again"
button, shown on the review page beside every retired posting whose current text has no
`ok` review and that has no `requested` or `running` row: "Tried and failed" when the
posting was never reviewed, "Reviewed, then the text changed" when its failures followed
a review of other words. The button sends
`POST /ai-review/retry/<posting_id>`. The command line does the same with
`vedetta ai-review --retry POSTING_ID`, a preview unless `--apply` is given.

*What is refused.* Both ways write nothing when the review is off, when
`config/review.yaml` has problems (as the Queue button is refused, since a row would
never be worked), when the posting is not retired (one that is not retired and has no
review of its current text is still a candidate of the paths A2 names), when the posting
already has a `requested` or `running` row, when the posting is no longer open and
workable, and when the posting's current text already has an `ok` review: there is
nothing to try again, and a call would spend on words already reviewed. While the
review is off the button is one of the review's pieces and answers the same plain 404 as
the others (A7); in every other case it says on the page why nothing was done.
`--retry` refuses each of these cases with exit status 1 and a message.

*What it costs.* Each press, and each `--retry POSTING_ID --apply`, opens one `reader`
row for that posting, which buys **at most one attempt** and is not charged to
`limits.daily`. A failure leaves the posting retired; a success clears its count.

*What a retired posting shows until somebody asks.* It stays on the review page (G4)
and is not reviewed again. One that was never reviewed is never shown as not
recommended (G5). One that was reviewed before its text changed shows that earlier
review only under its stale tag, whatever label that review carried, and its card says
that it is retired. One whose text has changed back shows the review of those words, as
any reviewed posting does, and has no "Try again" button.

A7's bound gains one term: one attempt for each press of "Try again", available to
anyone who can reach the review page.
