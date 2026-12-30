# Improvement backlog

**Date:** 2026-10-07
**Status:** Proposal. Ordered by value per unit of work. Items marked **done** were
implemented in this pass; everything else is a recommendation, not a commitment.

Drawn from re-reading the codebase, a pass against the
[Web Interface Guidelines](https://raw.githubusercontent.com/vercel-labs/web-interface-guidelines/main/command.md),
and from what comparable tools do — [Huntr](https://huntr.co/product/job-tracker) and
[Teal](https://huntr.co/blog/huntr-vs-teal) for the pipeline and gap-analysis
patterns, and the wider
[job-tracker field](https://prentus.com/blog/we-found-the-5-best-job-tracker-tools-on-the-market).

---

## Done in this pass

### A1 — `profile.yaml`, and the workable / excluded split **done**

The reported problem: the postings list showed everything, including roles ruled out
on paper by seniority, location or visa, so it could not be worked from.

The resolution keeps both the usability and the principle: **nothing is deleted.** A
posting excluded by the profile is counted, explained, and one click away, and the
count is always on screen. A filter that drops a posting quietly is the failure the
project exists to prevent; a fold behind a visible number is not.

Result on live data: **4,617 postings → 273 workable.**

### A2 — Three bugs found by running it **done; the second only on 2026-11-17**

- Two `style` attributes on the triage buttons, so the chosen state never rendered.
- `accept_level` was tested before `reject_level`, which read "Associate Renewals
  Manager" as junior.
- The profile labelled the right *level* as a `cluster`, so `tracks.require_match`
  was satisfied by "Trainee Accountant". The same mistake had just been corrected in
  `rules.yaml` and was reproduced in the profile module.

> **Correction, 2026-11-13 — the second bullet is a false statement, not history.** This
> entry and the changelog entry dated 2026-10-07 ("Running it found three bugs: ...
> `accept_level` tested before `reject_level`") both say the bug was *corrected*. **It was
> not.** What I can verify from the working tree:
>
> - `vedetta/profile.py:267-272` still tests `accept_level` (`:267-269`) before
>   `reject_level` (`:270-272`);
> - `tests/test_profile_level_and_tracks.py:69-75` is a *strict* `xfail` that asserts the
>   opposite order and says in its own comment "Commit c499800 announced this as fixed; the
>   code was never changed".
>
> What the operator verified with `git log -L265,275:vedetta/profile.py` (I could not run
> git in this pass, so this part is theirs, not mine): it returns **a single commit,
> `c499800`, dated 6 October 2026**. That is the commit that *introduced* the function, and
> its own message lists this bug among the three "found and corrected". The code at that
> commit is identical to today's. There was no later fix to point at.
>
> The correction arrives with **P1b**, which reverses the order (reject first); until
> then the bug is open and a title holding words from both lists reads `accept`. When P1b
> lands, the strict `xfail` above must be removed or the suite goes red; that is intended.
>
> **Closed on 2026-11-17 (`68b2b0c`).** P1b is in production: `reject_level` is tested
> **before** `accept_level`, the strict `xfail` is gone, and the suite went from
> 581 passed / 5 xfailed to **582 passed / 4 xfailed**. The two bullets above describe
> the code **until 17 November 2026** and are kept as written, because an entry that
> quietly changes tense leaves the next reader unable to tell a defect that was closed
> from one nobody ever noticed.
>
> Measured on a coherent copy of the real database before release: of 17511 postings,
> **one** changed visibility — id 13318, "Associate/ Vice President, AI Infrastructure
> Engineer", which sat in the default view with **no reason at all** and now reads
> `the title asks for a level above yours (president)`. **125** postings gained a reason
> they did not have, and **126** had the label `level-suitable` ("level matches …")
> replaced by `level-too-senior`. None of them carried a triage decision.

### A3 — `vedetta relabel` **done**

Labels are a cached judgement. Without this, editing `rules.yaml` or `profile.yaml`
appeared not to work: stored postings kept their old verdicts and anything just
un-excluded stayed hidden — the silent-failure shape again.

### A4 — Additive schema migrations **done**

`CREATE TABLE IF NOT EXISTS` does nothing to an existing table, so the new columns
needed `ALTER TABLE`. Additive only, by design: a start-up path must not be able to
run a destructive migration over the operator's triage decisions.

### A5 — Interface pass **done**

Card layout instead of a dense table; a visible focus ring everywhere; labels on
every control; human dates ("Today", "13 days ago", "23 Jul 2026") instead of raw ISO
strings; empty states that say what to do next; `aria-live` on flash messages; a
`beforeunload` guard on the configuration editor; a busy state on *Run Now*; skip
link, `color-scheme`, `theme-color`, tabular numerals, `prefers-reduced-motion`,
`content-visibility` on long lists.

---

## Recommended next, in order

### B1 — The sitemap adapter **done**

Six employers enrolled with verified per-source URL patterns: Example Alder,
Example Birch, Example Cedar, Example Elm, Example Fir, Example Hazel.
Verified live on the smallest of them — first pass 60 seconds for 66 postings, second pass
**0.9 seconds** with zero detail fetches, zero false closures and a stable content hash.

Two decisions worth remembering:

- **A first pass runs with no detail-page budget.** Capping it would leave the
  remainder to arrive as "new" tomorrow and be mailed as news when it is history.
- **A page with no `JobPosting` markup is skipped, not guessed at** from its HTML. A
  posting with an invented title is worse than a missing one, because it looks right.

Also fixed a latent defect found while writing it: a minimal re-sighting (a URL the
adapter already knows, emitted so the posting is not marked closed) would have written
the hash of an empty payload, making every sitemap posting look edited the moment edit
detection exists. The previous hash is carried forward instead.

### B2 — Workday and SmartRecruiters adapters **done**

Nine employers enrolled: Example Willow (the best structural fit on the candidate
list), Example Linden, Example Poplar, Example Yew and Example Holly on
SmartRecruiters; Example Oak, Example Rowan, Example Pine and Example Spruce on
Workday. Four platforms now cover **36 confirmed sources
across 39 employers**.

Both needed a second request per posting for the advert text, so the known-keys and
detail-budget pattern moved onto the base `Adapter` interface and the platform special
case in `run.py` went away.

**Two Workday traps, both found by running it**, and both producing a quietly partial
result — the worst kind here, since a board returning a third of its postings looks
exactly like a smaller board:

- `total` is reported on the **first page only**; every later page says `0`. Trusting
  it per page stopped the loop after two pages and returned **40 postings of 127**.
  A short read now raises rather than returning quietly.
- The listing hides multi-site postings behind **"2 Locations"** — 42 of 127 on the
  first board tested — which carries no place at all, so a third of the board could not
  be filtered by the facet that matters most. The detail document has the real
  locations and now replaces the count.

**Deliberately deferred:** three employers, of 2,068, 942 and 1,513 postings. Each means
thousands of detail requests against someone else's server on a first pass. That is a
decision to take, not a default to inherit.

### B3 — A "why is this excluded?" view per posting

The exclusion reason is shown, but not which rule produced it or what the matching
text was. When the filter is wrong, that is the information needed to fix it, and
right now it means reading YAML and guessing.

Cheap: the label already records `rule_id` and `produced_by`. Store the matched
substring too.

### B4 — Saved views **done, recorded 2026-12-28**

The segmented control covers workable / excluded / everything. What is missing is
"Ireland only", "no sponsorship needed", "early career". The URL already carries the
state, so this is a named-bookmark feature rather than new machinery.

*(2026-12-28: built. A view is a name and a query string kept in the settings as
`saved_views`, validated in `vedetta/configstore.py` and listed by `Config.saved_views`
in `vedetta/config.py`; the interface saves and deletes them through the same
configuration path as the editor, in `vedetta/web/app.py` (`save_view`, `delete_view`),
and offers them on the postings page.)*

### B5 — Digest grouping by employer

Twenty-one employers in one flat list reads poorly. Grouping, with the count per
employer, matches how the decision is actually made.

### B6 — A triage pipeline rather than three flags **done, recorded 2026-12-28**

Huntr's central idea is a board: saved → applied → interview → offer. The current
`interested / applied / dismissed` has no sense of progress. Worth stealing the
*stages*, not the Kanban: a status with an order, and the date it changed.

This overlaps with the existing application trackers, so it needs care — ADR-0007
keeps those authoritative and read-only. The right scope is probably "up to applied",
after which the tracker takes over.

*(2026-12-28: built. The stages are an ordered ladder, `STAGES` in `vedetta/triage.py`,
each move is stamped with its date in `triage.decided_at` and appended to `triage_event`
(`vedetta/db.py`), and the interface sets them in `vedetta/web/app.py` (`triage`). The
module says the ladder stops being authoritative after `applied`, as ADR-0007 requires,
and that no stage is ever inferred.)*

### B7 — Keyword gap analysis **done, recorded 2026-12-28**

Teal's distinctive feature: compare a posting against your CV and show which of its
terms you do not use. Useful, and it stops at *showing* rather than judging, so it
stays inside ADR-0006.

Cheap version: extract the posting's capitalised technology terms and diff them
against a list in `profile.yaml`.

*(2026-12-28: built, as the cheap version. `vedetta/skills.py` (`SkillMatcher.compare`)
splits the terms a posting names into those on the profile's `skills.have` list and
those on its `skills.watch` list, and reports a difference, never a score; the result is
stored per posting in `posting_skill` (`vedetta/run.py`, `label_posting`) and shown in
the digest (`vedetta/digest/render.py`) and as the Technologies facet of the postings
page.)*

---

### B2b — Country-less addresses defeat the location exclusions **done**

Found while verifying the sitemap adapter. schema.org addresses often give a city and
a region with **no country** — "Seattle, Washington" — so a profile whose exclusions
are country names does not match, the location is judged *unknown*, and the posting
stays workable. That is the safe direction by design, but it means a US-only board can
read as workable.

Still open, and now the whole of what is left of B10. Measured on 2026-10-09: 16
postings in the workable list name a US city and no country — "San Francisco",
"San Francisco, California", "NYC, Remote; San Francisco, California".

The adjacent half of this *is* fixed: a profile excluding "United States" used to
catch "Austin, Texas, United States" and miss "Denver, Colorado, USA", because
location rules were matched by raw substring against whatever spelling the reader had
written. Fragments are now judged by their canonical place names too, which took 94
postings out of the workable list. What remains needs a city to imply a country, which
is a different kind of knowledge.

Done on 2026-10-09, together with a region vocabulary the operator asked for, and the
two turned out to answer different halves of the same measurement. Before any of it,
**184 of 416 workable postings had no location verdict at all** - 44%, and a rule
naming countries could reach none of them. The causes, counted rather than guessed:

| cause | count | answered by |
| --- | --- | --- |
| a city and no country — "San Francisco", "Bengaluru", "Toronto" | 95 | city to country |
| no place at all, only a region — "Home based - Worldwide", "APAC" | 63 | the region vocabulary, and nothing else ever |
| nothing usable — "N/A", "LOCATION" | 16 | nothing; correctly unknown |
| a country nobody listed — Greece, Hungary, the UAE | 10 | the blocs |

**Regions and blocs.** `EU`, `EEA`, `Schengen`, `Europe`, `North America`,
`South America`, `Americas`, `Asia`, `Middle East`, `Africa`, `Oceania` can each be
written where a country was. `EU` is twenty-seven countries including the ones the
hand-written list had missed - Greece, Hungary and Bulgaria were all arriving as
*unknown* and counting as workable. The live profile went from thirty-nine excluded
countries to five lines.

For a reader with an EU passport the useful boundary is legal rather than geographic,
which is why the blocs are there: `Europe` includes the United Kingdom and
Switzerland, where this reader needs sponsorship, and those stay named individually
under `conditional`.

**A region in a posting gets a derived verdict**, not a configured one: it is worth
the best verdict among the countries in it, which is the rule already used for a
posting with several locations. A role open to all of EMEA can be done from Milan, so
it reads acceptable; APAC contains nothing acceptable, so it reads excluded. Capped
below `preferred`: a worldwide-remote role is not *in* Dublin, it merely allows it.

**A specific rule beats a region.** With `EU` acceptable and `United Kingdom`
conditional, a London posting reads conditional. Without that ordering the broad rule
erases the visa warning on the narrow one, and the reader applies for a job needing
sponsorship without knowing.

**City to country** runs only where a location names no country, and the label says
what was inferred and from what: "outside where you can work (United States, inferred
from San Francisco)". Thirteen cities are left out of the table by name, with the
reason written beside them - London is in Ontario as well as England, Birmingham in
Alabama, Georgia is a country as well as a state. US state names are in, because they
arrive constantly in schema.org addresses; two-letter state codes that collide with a
country code are not, because CA is Canada before California.

Result: **21 of 415 workable postings now have no location verdict**, and 16 of those
name nothing a human could place either.

The third option below was not taken and is not needed:

- ~~Fall back to the posting URL's host or the employer's country.~~ The weakest of
  the three, and the measurement says it would now reach five postings.

## Worth doing, lower urgency

### C1 — Per-source HTTP conditional requests

`ETag` and `If-Modified-Since` are already in the README as a claim and are not
implemented. An unchanged board should cost a 304, not a full payload. On 21 sources
it is politeness rather than performance, which is reason enough.

### C1b — Redeploy the interface automatically after a rebuild **new**

The interface is a long-running container, so it keeps whatever image it started
with. Build new adapters and its *Run Now* still uses the old ones — which reported
fifteen healthy sources as failing. It now warns about itself, which is the important
half, but the warning is a consolation prize for a step that should not be manual.

The build script should redeploy `vedetta-ui` after a successful image build. Cheap,
and it removes a class of confusing output entirely.

### C2 — Retire employers removed from the watchlist

An employer deleted from the configuration stays in the database and keeps appearing
as unwatched — the test "Example Corp" still does. The digest should distinguish
"configured but unreachable" from "no longer configured".

### C3 — A rule tester in the interface **done, see below**

Paste a posting's text, see which rules fire and why. The rule file is the part most
likely to be wrong and currently the only way to test a change is to run the whole
watch and read the output.

### C4 — Tracker import

ADR-0010 settled how the application trackers reach the server; nothing reads them
yet, so a posting already applied to is still presented as new.

### C5 — Digest in HTML

Plain text is honest and legible, and a short HTML version with the labels as chips
would be easier to scan on a phone. Keep the text part — never send HTML only.

### C6 — A real secret key for the interface

`app.secret_key` falls back to `os.urandom(32)`, so every restart invalidates the
flash-message session. Harmless today, wrong if sessions ever matter. Read it from
the environment file.

### B8 — A board that changes while being read is not a broken board **done**

The Workday adapter refuses a short listing: it keeps the first page's declared total
and raises if fewer postings arrive, because 40 of 127 once came back silently. Run 20
reported `listing stopped at 387 of 388 postings`. One posting had been taken down
between the first page and the last, which is a large board behaving normally, and the
run reported "1 source failing" over it.

Nothing is lost — that source's postings are simply skipped for the run and arrive on
the next one, still unseen and still new, and three of the last six Workday polls were
clean. The cost is to the reader: a failure notice that is usually nothing teaches the
reader to skip failure notices, and then a real one goes past unread.

Done as its own outcome rather than by widening the tolerance. A poll is now `ok`,
`empty`, **`partial`** or `error`, and `partial` has to behave correctly in both
directions at once: the postings are kept and reported, and nothing may be closed on
the strength of an incomplete listing. The second half is the one that matters — a
posting absent from a short listing may still be open, and the shortfall gives no way
to tell which posting it was.

The tolerance is two postings or one percent, whichever is larger, and the fault the
guard was built for (40 of 127) still fails it by a wide margin. The digest calls it
SHORT, with the shortfall spelled out, and deliberately keeps it out of the subject
line: a large board loses a posting mid-walk often enough that putting it there would
teach the reader to skim the subject.

Adapters gained a general `notes` channel for this — something that went oddly without
going wrong, recorded against the poll in its own column rather than in `error`.

### B9 — "asks for more years than you have: 40" **done**

Several Example Alder postings carry that label. No posting asks for forty years of
experience; the extraction is reading a number from something else on the page — "40
hours", a 401(k), a percentage. It is a `warn`, so it costs attention rather than
opportunities, but it is wrong often enough to be noise. The extraction needs a
plausible upper bound and a tighter pattern around the number.

### B10 — A source answering in the wrong language **done, and it was worse than this**

Example Alder's sitemap is being read from its French-Canadian site, so locations arrive
as `Krakow, Pologne` and `États-Unis d'Amérique`. City names survive it, which is why the
location rules still work on the Polish postings; country names do not, so a posting in
the United States reads as "location unclear - shown rather than guessed away" and
counts as workable. That is the safe direction to fail in, and it fills the digest.
Two parts were planned: pin the source to an English locale, and teach the place
extractor the country names it was meeting. Both done. But the cause turned out to be
ours, and the damage larger than the symptom.

Example Alder's `robots.txt` declares two sitemaps, `/ca/fr/sitemap_index.xml` and
`/global/en/sitemap_index.xml`. The adapter reads robots.txt and follows what it finds,
which is right for `sitemap-jobs.xml` beside `sitemap-pages.xml` and wrong for two
translations of one board. So **every Example Alder opening was stored twice** — 2,752
rows for 1,376 real jobs — under two URLs, with its location in two languages that
reconciliation had no way to match. The digest reported the same opening twice, in two
languages, as two new jobs.

Three fixes, at three different depths:

- the adapter follows **one translation per sitemap**, chosen by the source's
  `language` (English by default), and says in a note which it skipped and how to
  override. Two sitemaps count as translations only if they end in the same file name
  *and* at least one carries a language code as a path segment, so `/sitemap.xml`
  beside `/news/sitemap.xml` keeps both. `sitemap_include` / `sitemap_exclude` were
  added alongside the existing job-URL filters.
- the Example Alder source's `job_url_pattern` is pinned to `/global/en/job/`. The job
  URL is the tightest place to pin it: a French URL cannot be recorded whichever sitemap
  served it, and if Example Alder moves the path the source returns nothing and says so.
- `vedetta dedupe` folds the pairs already stored. 863 of them, proven two ways —
  matching normalised places, or a matching job identifier read from the URL with its
  trailing language marker removed. The identifier proof exists because Example Alder
  translates the *city* too, and Bruxelles does not normalise to Brussels; without it
  two thirds of the real pairs stood. Nothing is deleted: the duplicate is linked
  through `dup_of` and closed.

The place extractor now reads country names in seven languages and folds accents for
matching while keeping them for display — "Zurich" is matched, "Zürich" is shown. It
also turned out that the *profile* was matching location rules by raw substring, so a
profile excluding "United States" caught "Austin, Texas, United States" and missed
"Denver, Colorado, USA" entirely. Fragments are now judged by their canonical place
names as well.

What is left is in B2b, and it is the same symptom from a different cause: a posting
whose location is "San Francisco, California", with no country at all. 16 of those are
still in the workable list.

### B11 — The location filter as a tree **done**

The flat list held 102 values at three levels in one column ordered by count: `EMEA`
beside `Ireland` beside `Dublin`, 14 shown and the rest reachable only by searching.
Dublin is inside Ireland, so picking both found nothing that Ireland alone had not,
and the numbers read as though they contradicted each other.

Underneath it, the country counts were simply wrong. They counted only the postings
that wrote the country's name, so Germany said 11 while Berlin alone had 17. Rolled
up over everything inside it Germany is 24, and that is the number a reader is asking
for when they click it.

Four designs were mocked up against the real data before choosing one, and the
operator picked the tree. Research (Algolia, UXmatters) favours separate lists per
level over a hierarchical menu, because a menu cannot be searched and cannot hold two
branches at once; the tree here keeps every level independently multi-selectable,
which is the part that matters.

- **the hierarchy is a table**, `place_meta`, rebuilt by every run and every relabel
  beside the places themselves. Two sources for a parent: the table in `regions.py`,
  then co-occurrence in the postings for what it cannot place — London and Dublin are
  deliberately absent from the table, their names being ambiguous, and they are the
  two largest values in the facet. Co-occurrence needs a **majority and at least two
  sightings**: with a plurality it put "Oeiras" under Poland on the strength of one
  posting that listed two places.
- **selecting a country now finds what is inside it.** This was a query change, not a
  display change: without it the rolled-up count would have been a lie.
- **one row per place.** Milan and Milano, Genoa and Genova, Newcastle and Newcastle
  Upon Tyne, Dublin and County Dublin were separate options with a fraction of the
  count each, and a reader who picked one silently missed the rest.
- **regions are their own tier**, labelled "open to a whole region", and they stay
  literal: `EMEA` means a posting advertised for EMEA, not every European posting,
  or the row would mean nothing.
- **no JavaScript, and no `<details>` either.** A link inside a `<summary>` is
  ambiguous across browsers — a click may toggle the disclosure instead of following
  the link. A visually hidden but focusable checkbox with a CSS sibling rule has
  neither problem, and the row stays an ordinary link, which is what keeps every
  filtered view a URL.

Mockups: `claude.ai/artifact/7EnAErCD5a3aSPtYE15mBr` (private to the operator).

### C3 — A rule tester in the interface **done, as a Check button**

Wanted as "a box where you paste a rule and see what it matches". It arrived in a
more useful shape: a **Check** button beside Save on every configuration page, which
validates the box without writing anything and then answers the only question worth
asking first — *what would this do to the postings I already have?*

- **profile**: every open posting judged twice, by the file on disk and by the box.
  A table of verdicts before and after, and then the postings that would **stop being
  workable**, listed individually with the rule that decided each one. That is the
  expensive direction, so it is never summarised into a number.
- **rules**: which rules were added, changed or removed, and how many posting titles
  each new or changed rule matches. A rule reading **0** is the most useful thing the
  check says: a pattern can be perfectly valid and still match nothing on this
  reader's own board, and there was no other way to find that out short of saving and
  relabelling.
- **settings**: a key-level diff.

The reasoning lives in `vedetta/predict.py` and `tools/predict-profile.py` now calls
it, so there is one copy. The command line stays for a candidate file that is not in
the configuration directory yet.

### C7 — A prompt for writing the files with your own AI **new, done**

Writing `profile.yaml` from a blank page is what stops people using a tool like this,
and an assistant that has read the reader's CV can do most of it in a minute. Each of
the three generatable files now carries its own prompt, built by `vedetta/prompts.py`
and shown under the editor, with a plain-text page at
`/config/<name>/prompt.txt` for selecting it whole — a copy button would need script
and this interface has none.

Three things make the difference between a prompt that helps and one that produces a
plausible, wrong file:

1. **It carries the schema**, generated from the example file on disk rather than
   hand-written, so it cannot describe keys the code does not read. A model given the
   exact keys does not invent keys.
2. **It forbids guessing in the first rule**, not the last: collect every gap into one
   list of questions, ask them all at once, wait — and leave a key out rather than
   fill it in. This project's rule about silence, applied to the thing that configures
   it.
3. **It says where the personal half comes from.** A reader opening a fresh chat has
   an assistant that knows nothing about them, so the prompt asks for a CV to be
   attached and treats anything the assistant remembers as a bonus rather than a
   premise.

A second version of each prompt appends the reader's current file, for updating rather
than starting again. It is offered separately and says plainly that it carries their
own configuration into whatever assistant they paste it into — their data and their
call, but a choice they make rather than one made for them.

**No prompt for the watchlist**, deliberately. An assistant asked for a company's
hiring-platform identifier produces one that looks right, and during this project's
design two independent automated sources each returned a different company than the
one asked for. Those identifiers are confirmed by a human looking at real postings and
nothing else; the page says so where the prompt would have been.

### C8 — A key nothing reads is refused **new, done**

`location:` where the code wants `locations:` parsed perfectly, saved cleanly, and
silently stopped every location rule from applying. Nothing in the interface would
ever have said so. It is the likeliest mistake in a file written by hand or by a
language model, and it was invisible until the keys the code actually reads were
written down in `configstore.KNOWN_KEYS`. They are now refused on save, with the
nearest real key suggested.

Writing them down found two more things immediately. `trackers` is documented in the
shipped settings example and read by nothing — C4 — so it is listed as reserved rather
than silently tolerated, where whoever implements C4 will find it. And `extract` had
become a list of patterns while the rules validator still compiled it as a single
string, so **from that day the rules file could not be saved from the interface at
all**: it raised a TypeError rather than reporting anything. No test had ever put a
shipped example file through `validate`. Two now do, one from each side, so the keys
and the examples cannot drift apart.

---

## Found during Phase 2, not fixed (2026-11-13)

Six findings, and a seventh found while closing D1. D1–D5 are not changes in behaviour
made by P1–P4; D6 is a limit of rule B as P4 and P4b wrote it. Each was read in the
code, and where a fact comes from the operator's look at production rather than from
this repository, it says so.

### D1 — `placetree.derive` settles tied votes by the order of a `set` **done 2026-11-13: a tie leaves no parent**

For a place with no table parent, the parent country is the one with the most
co-occurrence votes (`vedetta/placetree.py:61-72`, `:80-86`). The countries of one posting
are collected in a `set` (`:66`) and iterated to add the votes (`:71`), and
`Counter.most_common(1)` (`:81`) returns, among equal counts, the one inserted first. A
`set` of strings iterates in an order that depends on the process's hash seed, so on a tie
the chosen country differs **between processes, on identical input**.

The operator ran it with three different `PYTHONHASHSEED` values: the parent of 10 to 21
places changed between them. Reproduced on the production copy with seeds 1, 2 and 3:
21, 10 and 20 places differ pairwise, 24 in all. `rebuild` runs at the end of every run
and every relabel (`run.py:528`, `:667`), so it happens daily. It can take
postings out of a view filtered by country, because selecting a country matches what is
inside it (B11 above).

**Not an effect of P4**: the code is the B11 code, pre-existing. It deserves its own patch.

**Closed: a tie is not a majority for either country, so the place gets no parent.** The
winner must now have more votes than the runner-up (`placetree.py`, `derive`), and the
place sits at the top of the location filter under its own name instead of under a
country nothing in the data preferred. The other way, the alphabetically first country,
was deterministic too but wrong more often than right. On production there are 27 ties:
21 are between a real country and one produced by D7 below, the other 6 come from
postings listing several countries at once (Hong Kong beside Singapore, a pan-European
list). Alphabetical order would have put Ciudad Mexico under Germany, five US states
under Israel, San Mateo under Canada and Slovaquie under Belgium, permanently and
without a sign that it was a guess.

Measured on the production copy against its stored `place_meta`: 800 places had a parent,
773 now; the 27 that lose it are exactly the tied ones, and none changes to another
country. 235 postings name one of them, 2 of them in the default view. **5 postings
drop out of a view filtered by country, none of them in the default view** (open,
workable), because the others also name the country themselves. Of those 5, four were in
the wrong country (Brussel under Germany, Slovaquie twice under Greece, a Ho Chi Minh
posting under Hong Kong) and one in the right one (San Mateo under the United States).
Three processes with different hash seeds now give an identical tree. The test that
proves it starts a process per seed, since one process cannot change its own.

### D2 — `discovered_by` is never updated and `evidence` is never written **done 2026-11-13: both fields now travel in both branches of the upsert**

**Closed 2026-11-13: both fields now travel in both branches of the upsert** (`vedetta/config.py`, `sync_watchlist`: `evidence` added to the `INSERT`, `discovered_by` and `evidence` added to `DO UPDATE`). `evidence` was already an admitted watchlist key (`configstore.py:188`), so nothing about the shape of the configuration changed. It appears in no source of the live watchlist yet, so the column stays empty in production until the operator writes it. Test: `test_discovered_by_and_evidence_reach_the_database_on_insert_and_update` (`tests/test_source_params.py`); the older test that pinned the old behaviour ("a photograph, not an endorsement") now expects the new value.

`sync_watchlist` inserts `discovered_by` (`vedetta/config.py:165-166`, `:180`) but leaves it
out of the `DO UPDATE` list (`:169-176`), so an edit in the watchlist never reaches an
existing row; a test pins this and calls it "a photograph, not an endorsement"
(`tests/test_source_params.py:201-204`). `evidence` is a column (`vedetta/db.py:41`) that
appears nowhere in the insert (`config.py:164-185`) at all. The watchlist validator
accepts both keys (`configstore.py:187-188`), so an operator can write them, see them
saved, and believe the database follows. **P3 does not fix either.**

### D3 — Workday and SmartRecruiters, with the detail budget spent, record the posting without its body **partly addressed 2026-11-29, not done: a spent budget now defers a new posting, three residues stay open**

**The account that follows describes the code as it was before D3 Window 1**, and is kept
because it is still the correct description of the defect. Its `path:line` references are
as they were at `ac351ff`: Window 1's patch moved most of them, so follow them in that
commit, not at HEAD. What changed, and what did not, is after it.

When `spent` reaches `detail_budget` the adapter skips the second request and still emits
the posting: Workday builds its text from `[title, location]` only (`workday.py:73`,
`:75-95`); SmartRecruiters from title, location and labels (`smartrecruiters.py:62-79`).
That posting is new, so its thin text is stored (`run.py:508-519`); from then on its key
is known, so later runs emit a re-sighting for it (`workday.py:66-69`,
`smartrecruiters.py:54-57`) and **the body is never read**. Rules scoped to the body, and
the skill line, never see it, and `relabel` keeps judging the stored thin text
(`run.py:626-633`). No note is left on the poll: the two notes in `workday.py` (`:159`,
`:177`) are about the listing, not the budget. The budget is 150 on a source that has been
seen before, none on a first pass (`run.py:134`).

The sitemap adapter did not store a thin row: past the budget it skipped the posting, so it
arrived on a later run (`sitemap.py:112-116` at `ac351ff`). **That is not the same as being
safe** - the skip left no note and no record at all, so nothing marked the posting as
waiting, and a URL that spends budget without ever becoming known starves everything behind
it. See D8.

**What Window 1 changed** (2026-11-29, branch `d3-finestra-1`). Past the detail budget a
**new** posting is no longer emitted from its listing row: it is left out, and the poll
carries one note. The three adapters with a budget are Workday (`vedetta/adapters/workday.py:118`),
SmartRecruiters (`smartrecruiters.py:64`) and the sitemap adapter (`sitemap.py:128`), each
calling the new helper `Adapter.deferred` (`vedetta/adapters/base.py:268-293`). For three
deferrals with a budget of 150 the note reads:

    3 adverts were not read and not recorded on this poll: the detail budget of 150 was
    spent. A later poll reads them: <url>, <url> and 1 more

`deferred()` **never sets `incomplete`**, on purpose: a `partial` poll suspends closures for
that employer (`vedetta/run.py:178-179`, and `close_missing` at `run.py:395-397`), and a
board that regularly publishes more than the budget would then never close a posting again.
Whether to flip that is an open decision the operator takes after the first real deferral
notes.

**Decision 2 and the evidence it was waiting for (recorded 2026-11-29, nothing
decided).** Decision 2 is whether Workday and SmartRecruiters should mark a read
`incomplete` while deferring requests. This record said it waited for the first real
deferral notes and that none existed. **That was wrong as a statement about
production.** It was measured on the replica, where a run produced none because the
detail budget is 150 and no source exceeded it, and it was then carried over as if it
were true of production: a replica measurement reported as a production fact. On
production there are **exactly six notes on every run from 70 through 79**, the same six
each time, four of them deferrals. The evidence had been there for at least ten runs.

The case this decision exists for is live. On **run 79** the source `example-spruce`
reported `outcome=ok` with `item_count=176`, while its note says **12 requests were refused
with 429 and no `Retry-After`, so they were not asked again**: twelve adverts never fetched,
on a poll the digest treats as a complete read. Nothing marks that run or that source as
incomplete. Across runs 70 to 79 the shape `ok` **with** a 429 deferral note occurred
**twice**: run 70 (11 deferred, 182 items) and run 79 (12 deferred, 176 items). On the
other eight runs `example-spruce` errored outright, and an error is visible to the reader;
so the case that matters is the rare one, a silent gap inside a successful read. As
observed, and without interpretation: run 79 ran at 22:41 UTC rather than at 05:00, and
it is one of the two runs where `example-spruce` answered `ok`. One observation is not a
pattern; the production runs 62 to 79 are tabulated in D10, and the figures here are
production's. Whether `incomplete` should be set is the operator's decision and is not
taken here.

**Decision 2 is taken: `incomplete` stays unset (operator, 2026-11-30).** A deferral
goes on leaving a note and nothing else. The evidence above is what decided it, and it
decided against the change: the shape it would have caught occurred twice in ten runs
on one source, and on both of those runs setting `incomplete` would have suspended
**every** closure for that employer. On a board that routinely publishes more than the
budget the suspension would be permanent, and postings filled in the world would stay
listed as open for ever - which is the defect of D15, multiplied by the number of such
boards. The price accepted, written down so it is not rediscovered as a surprise: an
advert deferred by a spent budget is invisible to the reader until a later poll reads
it, and the only trace in the meantime is the poll note. Not revisited unless a deferral
is measured to have outlived several runs, which is what D3 Window 3's durable queue
exists to make impossible.

Seeding passes `detail_budget=None` (`run.py:134`) and stays unlimited; a budget of
`0` now means "defer everything".

**The residue, in three items.** Without them "D3" reads as "no thin postings any more",
which is not so.

1. **Sitemap starvation.** On the sitemap adapter a binding budget leaves **no row at
   all**, so the measurement below cannot see it there and says nothing about it. It has
   its own entry, D8.
2. **The detail-failure path still records a body never read.** A detail request that
   fails, as opposed to a budget that is spent, still emits the listing text: both
   `_detail` methods return empty on a non-200 and on an exception
   (`workday.py:331`, `:328`; `smartrecruiters.py:135`, `:138`) and the caller emits the
   posting anyway. It is deliberate, and both docstrings say so, in their own words:
   *"A failure here is survivable and silent on purpose... Dropping the posting because its
   description would not load would turn a minor fault into a missing opening"*
   (`smartrecruiters.py:126-131`, verbatim), and *"A failure is survivable and deliberately
   quiet: the posting is still recorded and still shown, just with fewer labels"*
   (`workday.py:301-304`, verbatim). Unchanged for new postings; addressed for the archive by
   Window 2 (`reread-text`).
3. **The note carries two links and then a count**, not a link per posting, so the
   operator cannot read every deferred URL out of one poll.

**Measured on production, 2026-11-27.** Production held **no budget-thin row at all**. The
20 listing-only rows that do exist - 19 open, 1 closed - are all from source 39, runs 67
and 70, whose poll notes contain `429`: they come from **refusals**, not from a spent
budget. This is why Window 2 is aimed at the refusal-thin rows.

**Opened by this work, and unrelated to D3's own residue:** Window 2's groundwork routed the
SmartRecruiters advert read through `retrying`, which turned the retry note from at most one
per poll into one per advert. That is **D9**, filed with its measurements; it is a
consequence of closing D3, not a part of it.

**Still committed to a later window.** The hard guarantee, a durable queue, is Window 3
or later and needs its own council. Until it lands, the bound on a deferred posting is
arithmetic plus a visible note, not a guarantee.

### D4 — `raw` is cut at 200,000 characters *after* serialisation **done: pushed and deployed on 2026-11-30 at `00941b8`; the post-release census after the first scheduled run is the last step**

**The defect.** In `reconcile` (`vedetta/run.py`), inside the only `INSERT INTO posting`,
the writer stored `json.dumps(item.raw, ensure_ascii=False)[:200000]`. The slice ran
**after** serialising, so an oversized payload was cut wherever the 200,000th character
fell, usually inside a value, and what was stored was bounded text that is **not JSON**,
indistinguishable to a reader from a whole payload. That is the wrong shape for a bound:
a bound on a serialised document has to be applied before serialising, or to the document,
because once the text is cut nothing says it was cut. After P4 `relabel` does not read `raw`
any more, so the cut did not corrupt labels, but the cell stayed unreadable:
`backfill-text` counts such Greenhouse rows apart as `unreadable` and so does `reread-text`.

**The decision, the operator's.** Remove the bound, rather than lower it or handle the
overflow. `posting.raw` is now **readable JSON or absent**: `{}` means the adapter had
nothing, and a cut cell can only predate the patch. **The price, owned:** nothing caps the
column now. There is no note, no count and no check, and its growth was written
here as showing only as a larger database, which nothing reports; **that was false by
omission, see the corrections below**.

**The census, read-only on production after run 78, 2026-11-29.** Every figure is from that
one state. `posting.raw`: **18,997 postings**; **0** NULL; **0** empty; **0** cells at or
over 200,000 characters; **0** that fail to parse; median **1,051**, 90th percentile
13,428, 99th percentile 22,374, **largest 50,515**, a quarter of the bound that was
removed. So **no cut cell exists in this installation**: the defect was real and
**latent**, with no live instance. `raw = '{}'` is also **0**.

**Weight, same state.** All of `posting.raw` is **97,580,125 characters, 93.1 MiB**; all of
`posting_text.text` is **59,261,066 characters, 56.5 MiB** over 8,694 rows. So `raw` weighs
**1.65 times** every advert text put together, while covering 18,997 rows against 8,694.
Per platform, one row per posting, the platform of the lowest-id sighting:

| platform | characters | MiB | share | postings |
|---|---|---|---|---|
| greenhouse | 87,201,704 | 83.2 | **89.4%** | 7,768 |
| sitemap | 9,122,697 | 8.7 | 9.3% | 9,284 |
| smartrecruiters | 873,511 | 0.8 | 0.9% | 498 |
| workday | 382,213 | 0.4 | 0.4% | 1,447 |
| **total** | **97,580,125** | **93.1** | 100% | **18,997** |

The platform rows sum to the column total with a difference of zero, and that check is the
point: `sighting` has to be collapsed to `min(id)` in a CTE first, because a `sum()` over an
uncollapsed join adds the same cell more than once. An earlier measurement of this same
quantity got 84.4 MiB and 91% that way, and was wrong.

**Tests.** Five tests were written first (`3e66d62`), two red before the patch. The patch
(`c5000fb`) changed the writer and repaired four tests that had pinned the old behaviour;
`96f784f` wrote the contract into the schema and corrected the prose that still said the
cut in the present tense. Four of the new tests are in `tests/test_raw_bound.py`: an
oversized payload is stored whole; escaping can push the serialised text past the old
bound; a posting with no `raw` is stored as the two braces; a Greenhouse `text` of `None`
is `None` and raises nothing. The fifth is in `tests/test_relabel.py`, because it needs
that file's machinery: a cut cell, forged after the run on a posting whose stored text has
been removed, is still counted apart by `backfill`. What is distinctive about it is that it
has to keep exercising a shape the run path can no longer produce, which is why it is
forged. Suite: **690 passed, 4 xfailed, 0 skipped** on the author's PC at `bc96d75` (692
after `a63b9ee`, see the finding below). The reason for that number: the frozen
production-schema fixture was copied from the server into `tests/fixtures/` for this work
(schema only, no data rows, gitignored), so four tests that normally skip now run. **On a
clean clone the suite said 686 passed, 4 skipped at `bc96d75`, and that was right for that
commit.** After `a63b9ee` added two tests it is **688 passed, 4 skipped, 4 xfailed**,
measured on an export of `c8f776c` with no production fixture, by the reviewer and then
independently by the author: 692 minus the four `[prod]` cases that skip when the frozen
schema is absent. **The commit messages of `a63b9ee` and of `c8f776c` both say 686**; that
figure was carried forward without being re-measured, and it is wrong for those commits.

**Mutations**, each applied to the committed patch and reverted, all six dead for the right
reason. M1, restore the slice: killed 4 tests. M2, `[:400000]`: 1. M3, store `None` for an
empty payload: 1. M4, drop `ensure_ascii=False`: 2. M5, drop the `if raw` guard: 1, with
`TypeError`. M6, `except ValueError: job = {}`: 2. **The plan's own table was wrong twice:**
it said M1 would kill 2 and M6 would kill 1.

**What the evidence does not establish.**

- **No production evidence exists yet.** The replica run and the two production censuses
  are later tasks and have not run. Everything above is a read of production before the
  patch, plus the suite.
- **The `{}` contract has never occurred in this installation** (0 cells), so the test that
  pins it guards a path with no live instance.
- **No cut cell has ever existed here either**, so the unreadable paths of `backfill` and
  `reread` are exercised **only by forged cells**. The forged shapes were checked
  byte-for-byte against what the pre-patch code really stored, by sha256, but they are still
  forgeries.
- **Nothing detects unbounded growth.** The price of the decision above is not measured by
  anything the project runs.
- **The bound never fired here.** The largest payload ever seen is a quarter of it, so that
  the removal costs nothing today says nothing about a payload that would have crossed it.
- **The schema contract comment will never appear in production's stored schema text.**
  `CREATE TABLE IF NOT EXISTS` is a no-op on an existing table, so the comment lives in the
  source and in newly created databases only. A reader querying production's `sqlite_master`
  will not find it.
- **The cost of an unbounded `raw` is not only disk.** `facets.py` selects `p.*` for up to
  200 rows per `/postings` page and `digest/rebuild.py` does the same once per run, so every
  cell passes through memory. The statement above that its growth "shows only as a larger
  database" was false by omission. The impact is low at today's sizes (largest cell 50,515
  characters), and nothing measures it.
- **One of the forged cells is deliberately not a shape the old code produced.** The test
  that forges at 150,000 characters was built that way on purpose, so that it holds both
  before and after the patch; the byte-for-byte sha256 equivalence with what the pre-patch
  writer really stored therefore covers only the forgeries cut at 200,000.

**A surviving mutation, found by the final review and closed.** The review invented a
seventh mutation: deleting the `if raw` guard in `reread._entry` left the whole suite green,
although two docstrings in that file call the guard load-bearing. Without it
`json.loads(None)` raises `TypeError`, which the `except ValueError` beneath does not catch,
so one row with a NULL `raw` would have stopped the whole `reread-text` command. Commit
`a63b9ee` closed it with two tests, one on the function and one end to end, and both die to
that mutation with that `TypeError`. The suite is **692 passed, 4 xfailed, 0 skipped**. The
plan's "guard window" asked for a comment, when the gap was the absence of a test: the
comment already existed.

**Corrections to this record and to the commit messages of the branch.** Commits are not
amended, so the false claims are named here.

- `96f784f` claimed that `docs/data-model.md` now says `raw` is the platform payload, kept
  verbatim, and that this had become true. It had not. The sitemap adapter stores `raw` as
  the item without its `description` key (it builds the dict by filtering that key out),
  which is 9,284 of 18,997 postings, the largest platform by count, and an old database can
  also hold a cut cell. So `raw` is not verbatim, for a reason unrelated to the bound this
  patch removed. The column's comment now says the payload as the adapter chose to keep it.
- `96f784f` also said the four `[prod]` tests that skip without the fixture "are the four
  that compare the schema text stored by SQLite", and that without the fixture an error in
  the schema comment would have passed locally. That is wrong about those tests. Only one of
  them compares `sqlite_master.sql` for tables the schema knows; another compares it only
  for an orphan table the schema does not define; the other two compare rows and perform
  inserts. What the fixture buys is a run of those four tests against a production-shaped
  database, which is worth having, but they are not four schema-text comparisons.
- `96f784f` also said line numbers had been removed from the prose. Three places still
  cited `backfill.py` by line number, and that commit lengthened the module docstring by two
  lines, so the citations were already wrong: the docstring of the `greenhouse_text` test in
  `tests/test_raw_bound.py`, one sentence in `docs/adding-an-adapter.md` and one in
  `docs/adding-a-sector.md`. All three now name the function or the opening docstring of
  `vedetta/backfill.py`. These were not part of D12's count of `run.py:<line>` citations.

**Left open, and not this patch's to decide:** whether Greenhouse's `raw` should carry
`content` at all (D11), the `run.py:<line>` citation sweep (D12), and two stale comments in
tests (D13, D14).

**The real run on the replica, 2026-11-30 (task 13 and 14 of the plan).** The patched
writer polled 35 real boards from the PC and wrote to a copy of the database. **Database:
the replica**, whose run numbering is its own: this is **the replica's run 79**, started
2026-11-30T10:30:31Z and finished at 10:32:35Z, and it is not production's run 79. The
prediction for all six conditions was written before the run started, in the operator's
own notes, so that no condition could be decided after seeing the result.

| condition | expected | measured |
|---|---|---|
| `run.state` | `finished` | `finished` |
| poll outcomes in line with the previous run | 35 `ok`, as the replica's run 78 | **35 `ok`, 0 changed outcome, 0 with status 429** |
| every posting of this run has `raw` that parses | 39 of 39 | **39 of 39; 0 NULL, 0 empty, 0 unparseable** |
| a poll note about the bound | none | **0** |
| no count falls | postings, texts, sightings, polls up only | **+39, +39, +8,754, +35** |
| cells at or over 200,000 characters | 0 | **0; the largest cell is still 50,515** |

Two further results, measured against the copy taken before the run rather than asserted:

- **No pre-existing `raw` cell was touched.** The column grew by **exactly 155,847
  characters**, which is exactly the sum of the 39 new rows, and row by row **0 of 19,142
  pre-existing cells changed length**. The new writer only inserts, and this run shows it.
- **Each of the 39 new cells is byte-identical to `json.dumps(parsed, ensure_ascii=False)`**,
  which is the contract D4 wrote into `db.py`, checked by re-serialising what was read back.
- The row arithmetic closes: 8,854 open before + 39 new - 250 closed + 14 reopened = 8,657
  open after, which is the measured figure, with **0 postings disappearing**. The closures
  and the reopenings are `close_missing` working as designed and are not D4's subject.

**What this run does not prove, and it is the important half.** The largest payload ever
measured is **50,515 characters**, a quarter of the old bound, so on all 19,000 postings the
old code and the new one write the same bytes: a real run **cannot** exercise the removal.
What proves the removal is T1 and T2 in `tests/test_raw_bound.py`, which build a payload
over 400,000 characters and one pushed past the bound by escaping alone, and which were
seen to fail under the `[:400000]` mutation. This run proves the complementary thing, which
no unit test can: that the new writer breaks nothing on real data from real boards.

**One figure did not reconcile, and the pre-deploy census settled it by measurement.** The
census in `vedetta/run.py`'s comment and in D11 reads "measured read-only on production
after run 78, 2026-11-29: 97,580,125 characters across 18,997 postings", while the
replica's base before its run 79 was **18,972 postings over 97,626,053 characters** - more
characters over fewer postings, which cannot both describe the same database. Measured on
production on 2026-11-30: **19,018 postings after run 80**, with run 80 bringing 2 new and
run 79 bringing 19, so production held **18,997 after its run 78**. **The recorded figure
was right.** What was wrong was the belief about where the replica came from:

- the replica's run 77 started **2026-11-27T18:00** and brought **88** new postings;
  production's run 77 started 2026-11-28T05:00 and brought **84**. They are different runs
  with the same number.
- So the replica was copied from production after production's **run 76**, not run 78, and
  it carries **two** hand-triggered runs of its own, its 77 and its 78 - now three, with the
  run 79 of this task. The two undelivered digests in its outbox are those two runs.
- The arithmetic closes exactly: production through run 76 is 18,968 - 84 = **18,884**; the
  replica through its own run 77 is 18,884 + 88 = **18,972**, which is the measured figure.

**Two consequences worth more than the reconciliation itself.** The replica is **three days
behind** production, not one, so a count taken there is not production's count of the same
day. And its run numbering collides with production's at **77, 78 and 79** - three
collisions, not the one the record claimed. A figure from the replica has to name both the
database and which database's run, which is the rule this record already wrote for itself
after the figures of 2026-11-29 went wrong.

**The queued digest.** The run queued `runtime/outbox/run-79.txt` on the replica, beside
`run-77.txt` and `run-78.txt`, all three undelivered and to stay that way. "The digest is
queued" was not among the conditions and was not treated as one.

**Rollback for this run**: the copy taken before it, `runtime/vedetta.db.pre-d4-20261130`
with its `-shm` and `-wal`, inside the replica's `runtime/`.


### D11 — Should Greenhouse's `raw` carry `content` at all? **deferred to a window of its own by the operator, 2026-11-30: not before D4 has production evidence**

Raised by D4's census, and kept out of D4 on purpose: D4 decided what happens to an oversized
`raw`, not what `raw` holds. The facts, without a decision:

- `posting.raw` is **89.4%** Greenhouse (87,201,704 of 97,580,125 characters, 83.2 of 93.1
  MiB, over 7,768 of 18,997 postings), measured after run 78, 2026-11-29.
- That platform's payload repeats the advert body, which `posting_text` already stores whole
  and unbounded.
- `raw`'s only reader skips exactly the rows that have a body.
- In the same state `raw` weighs 1.65 times all of `posting_text.text` (56.5 MiB over 8,694
  rows).

The decision to name: whether the payload stored for a Greenhouse posting keeps `content`,
drops it, or keeps it some other way. It changes what is stored for a source that is polled
every run, it is a data-model change and has its own window; it is for the operator.

**Deferred, 2026-11-30, by the operator, with the reason.** D4 has just changed the only
writer of `posting.raw` and has no production evidence yet; changing twice in one week what
that column holds would leave no way to attribute a later fault to one change or the other.
One question to answer inside that window, before anything is dropped: `posting_text` has
**8,694 rows against 18,997 postings**, so most postings have no stored text at all, and the
reason for that is not established here. Dropping `content` removes the second copy of the
body - the one `backfill` rebuilds a text from - so why the first copy is missing for two
postings in three has to be understood before the second is given up.

### D12 — The `run.py:<line>` citations are wrong in 8 files **open, a sweep**

D4's patch inserted 14 lines above the `INSERT INTO posting`. **Measured at `a63b9ee`:
36 first-position citations of the form `run.py:<number>` past that point**, 38 counting
the two `, :NNN` continuations, **across 8 tracked files**, **4 of them in
`vedetta/reread.py`**, plus one in `tests/test_reread.py`. **The earlier figures in this
record were wrong, and the commit messages disagree with each other:** `c5000fb` said 39,
while `bc96d75` and this entry said 38, 40 with continuations, 9 files and five in
`vedetta/reread.py`. The three figures were taken at different commits of this branch, and
commits in between removed some of the citations. **The earlier counts cannot now be
reconstructed from the record:** the "9 files" is only reached if the gitignored
`CHECKPOINT.md` is counted, which the record never said. This is the mixed-states error
again, counts taken at different moments and reported as one, which is the same mistake
this patch's own record criticises the plan for. The honest
version: several were **already** wrong before this patch, so the accurate claim is that each
shifted by a further 14, not that D4 broke 38 correct citations. The project's standing
decision is to cite functions, not numbers, because a number is wrong at the next patch.
The fix is a sweep that replaces each with the function and the text it points at, and it
has its own window. D4's own entry above carries none.

### D13 — The module docstring of `tests/test_relabel.py` describes a world before `posting_text` **done 2026-12-28: the docstring is rewritten from what `relabel` does now**

Its "What it gets wrong today" paragraph says the `posting` table keeps no text, which is
false. Its "How this file is built" list still says `_forget_text` "does nothing today" and
speaks of "Once P4 stores the text" when P4 has shipped. The paragraph needs rewriting from
what `relabel` does **now**, and the four `strict=False` xfails it calls known defects should
be re-checked at the same time.

**Three imprecisions left in D4's own record belong with this rewrite**, and were left
deliberately rather than corrected in a round of their own: the final reviewer judged none of
them false and none worth another pass, and that judgement was asked for rather than taken by
the author, who had by then been wrong about this record four times.

- D4's test paragraph says four of the new tests are in `tests/test_raw_bound.py`. That is
  true of the five written before the patch, which is the scope its opening sentence sets,
  but the file now holds five because the commit that closed the surviving mutation added one
  there. A reader who counts the file will see the difference.
- D4 says only one of the four `[prod]` migration tests compares the schema text SQLite
  stores "for tables the schema knows". The one that does compares the **whole**
  `sqlite_master` snapshot between two connects, the orphan table included. The record is
  narrower than the truth, not wrong.
- A commit message says the code has not moved since the patch itself. That holds for
  behaviour: since then only docstrings, comments and one line of CLI output changed. That
  line is text an operator reads, so "no code" is loose, though no logic moved.

*(2026-12-28: the docstring of `tests/test_relabel.py` now describes `relabel` as it is: a
posting with a row in `posting_text` is judged again whole on that text, one without has
only its title rules judged again, and no test in the file is an expected failure. The
three imprecisions above were left as they are.)*

### D14 — An obsolete comment in `tests/test_migrate_existing_db.py` **done 2026-12-28: comment only**

It says both frozen schemas already have every column in `MIGRATIONS`. That is false for
**both** schemas: neither has `source.params`, and the migration adds it to each. (An earlier
version of this entry said the comment was false for the production schema only, which
understated it.) For production it is also why `source` is the one pre-existing object whose
stored text changes on connect. The behaviour is correct
and predates D4; only the comment is wrong.

*(2026-12-28: the comment in `tests/test_migrate_existing_db.py`
(`test_d_migration_definitions_are_nullable_or_defaulted_and_match_schema`) now says that
the review schema has every column in `MIGRATIONS` and that the repo and prod schemas
lack only `source.params`.)*

### D15 — A disabled source leaves its postings open **the adapter is written (2026-12-07), deployed 2026-12-09; the new route was confirmed on 2026-12-09, and its first `ok` poll is expected to close the 152 (see "What the operator should expect at the first healthy poll"); the general rule of ADR-0022 is built (2026-12-25) and has run on the scheduled run since 2026-12-26**

Found on 2026-11-30 while measuring something else. **Measured on production after run
79 by the orchestrator, read-only; the code facts were read in the repository.**
Counts, dates and platforms only: nothing here names the employer or its sources.

**What this adds to D5**, so nobody has to check. D5 (closed) covers the cause and the
reporting: the 404, the disabling, the unverified replacement, and that `unwatched`
reaches the digest and the dashboard. It does not cover the consequence, which is this
entry: 152 postings stay counted and listed as open, because `closed_run IS NULL` is
what the dashboard, `facets` and `insights` filter on and none of them knows about
`unwatched`. The digest lists the employer as unwatched while the views show 152 of
its openings as live, and nothing says for how long.

**The state.** One Greenhouse source has `source.enabled = 0`, with
`verified_on = 2026-10-07`, and its employer is still enabled. Its last eight polls,
runs 53 to 60, were all `error` with `http_status=404` and a message saying the board
was not found and the identifier is wrong. It has not been polled since run 60. Run
79 had 35 eligible sources and polled 35. That is the run working as designed: the
selection (`verified_sources`, in `run.py`) takes only sources with `s.enabled = 1
AND e.enabled = 1 AND s.verified_on IS NOT NULL`, so a disabled source is never in it.
It is the one source in the database that is verified but not eligible.

**What stays open.** That employer is the only one with open postings and no poll at
all in run 79: **152 postings, last sighted in run 49, 2026-11-02**. `close_missing`
(`run.py`) closes an employer's postings only if that employer has at least one `ok`
poll in the run and none that is `error` or `partial`; an employer with no poll in the
run is not in its list, so nothing is closed. That is deliberate (ADR-0012, and D10
says not to change it). Its reasoning is written for a source that is failing for now.
For a source that is disabled for good, nothing ever ends it, so the 152 stay open.

**What does report it, and what it leaves out.** The employer is not silent. Its
second source, on a different platform, has `enabled = 1` and `verified_on = NULL`,
which is by design stored and never polled (the schema comment in `db.py`). So the
employer has no source that is both enabled and verified, `unwatched` (`run.py`)
lists it, and that list reaches the digest (`NOT WATCHED - no confirmed route exists
for these employers`, in `digest/render.py`) and the dashboard (`Not watched`). D5
records how it got there. What the report does not carry:

- how long ago the employer was last looked at, or that a source was disabled rather
  than never confirmed. The line is the employer name and its careers URL;
- that postings of that employer are still counted as open. The open-postings count on
  the dashboard (`web/app.py`), the facets (`facets.py`) and the insights
  (`insights.py`) filter on `closed_run IS NULL` and do not look at `unwatched`, so
  the 152 are counted and listed like any other open posting.

A search of `vedetta/` for anything else that reports a source configured but not
eligible found only that `vedetta init` counts sources **without** `verified_on`,
and `vedetta check` (`db.check`) reports no source count at all, so a source disabled
after being verified is in neither. No test asserts the `NOT WATCHED` text; the two
that mention `unwatched` pass it empty.

*(2026-12-24: the report now carries the two things listed above as missing. Each
`unwatched` row has `open_postings`, `last_seen`, `last_polled` and `gap` (`route
switched off` or `never confirmed`), the digest's `NOT WATCHED` lines and the
dashboard's "Not watched" table show them, and the dashboard's count links to the
posting list filtered by that employer. The counts are unchanged and no posting is
closed: the hole described here remains. A digest rebuilt for a past run still has an
empty list. The `NOT WATCHED` text is now asserted in `tests/test_unwatched_report.py`.)*

*(2026-12-24: this hole is to be closed in general on the write side, by the
rule recorded in
[ADR-0022](decisions/ADR-0022-no-route-postings-are-ended.md). A scheduled run
would end the open postings of an enabled employer that has no enabled, verified
source, after a wait, label them as ended for no route and never as closed, and
restore them when a route comes back or the rule is switched off. The state is
this: the operator accepted ADR-0022 and its three values on 2026-12-24, and
nothing is built. The values are 28 noticed scheduled-run dates, a limit of 750
postings in one run, all or nothing, and employers switched off as a whole
staying out. So the hole remains. Three shapes stay unfixed, as the record
declares them: employers switched off as a whole; sources removed from the
watchlist file, which stay enabled and are polled; and sources that are enabled
and verified but silent, refused or failing, which close nothing.)* (Built on
2026-12-25, not deployed: see the paragraph dated 2026-12-25 below; running since 2026-12-26: see the paragraph dated 2026-12-28.)

#### The adapter, written 2026-12-07

`vedetta/adapters/ashby.py`, registered with one import and one entry. It serves the
two employers that were waiting for it: the one whose 152 postings this entry is
about, and one whose **only** source is this platform and has never been polled.
**Eightfold is still missing**, one source: that is the last platform in the database
with no adapter, and after this one 38 of 39 sources are on a platform the code can
serve. *(2026-12-08: the Eightfold adapter is written; deployed 2026-12-09, after a trial
against the real board on a copy the same day; what it leaves open is D31.)*

**Five things measured against the platform's own demo board** — no watched employer
was queried — that its public documentation gets wrong or omits. They are recorded
because the next adapter for it will need them:

1. **A field `id` exists and the documentation does not list it.** A UUID, the first
   key of every posting. It is the only identifier that is not derived from the title,
   so it is `platform_key`. Without it every posting would come back new on every run.
2. `jobUrl` is the board URL plus that same UUID, not a slug from the title.
3. `compensation` is **inside** each posting; the documentation's example puts it at the
   top level, while its own table puts it inside.
4. `address.postalAddress` also carries `postalCode`, which the table omits.
5. The documentation's example JSON is **syntactically invalid**, so it cannot be used
   as a fixture.

Also measured: the plain and HTML descriptions arrive in the listing, so one request
serves a whole board and there is no pagination and no detail budget; a board weighs
about 3 MB and the adapters have no size cap, only a 25 s timeout; `publishedAt` is
"last published", not first seen; and the country arrives as a full name
(`"France"`), sometimes as `"USA"` in the secondary locations, and never as a
two-letter code in what was read. One value was not a country at all but
`"European Union"` — see D18.

**The location is composed, not copied**, which is B2b applied at the adapter: the
platform's free-text label, plus the address's country when the label does not already
name it, compared whole-word because were the country ever a code, `"US"` is inside
`"Houston"`. Verified in the code by an independent reviewer and measured over 720
label-and-country pairs: a verdict is the **best** of the fragments
(`profile.py`), so adding a fragment never lowers one that already exists; 95 pairs
moved from no verdict to `excluded`, which is the direction B2b asks for. The real
trap of this platform is that `addressRegion` can be `"CA"` meaning California while
the country is `"USA"`, and can also hold a country's own name: measured, `"CA"` alone
is judged *unknown* and is not taken for Canada.

**What the operator should expect at the first healthy poll**, because none of it is
obvious:

- `close_missing` decides **per employer**, not per source, so the 152 postings
  frozen since run 49 are closed **in that same run**. If the poll comes out `empty`
  or `partial`, nothing is closed.
- No avalanche of "new" in the digest: the new source has no sightings, so it is
  treated as seeding and its postings are `seeded`, not `new`. The report will show a
  `closed` of about 152.
- The cross-route match (`reconcile`, rule 2) needs the normalised title **and** the
  normalised location to be identical, and `normalise` strips punctuation. **Measured
  against the real board on 2026-12-07: not one of the 152 matches — zero.** The board
  serves 137 postings; 63 share a stored title but not its location, 82 stored titles
  are no longer on the board at all, and 64 board titles were never stored. The cause
  is not a country-less old location — every stored location already ends in a
  recognised country — but the composition: the platform says `"Paris, France; Remote"`
  where the old route stored `"Paris, France"`, and the multi-location postings carry
  up to ten fragments. An earlier version of this entry bounded the risk by the wrong
  measurement and is corrected here.
- **And it costs nothing, which is the number that decides it.** Measured: **none of
  the 152 carries a triage decision or a triage event — zero.** So the 63 recreated
  rows lose no recorded judgement; they appear as new postings carrying a *possible
  duplicate* label towards the closed row, which is noise in the view and not a loss in
  the database. Had any of them been triaged, this would have been a real cost and
  worth carrying the decisions across first.
- **Deploying this changes nothing by itself.** Measured in a container against a copy
  of the real configuration: both sources sync as enabled with `verified_on` unset, so
  neither is polled until a human confirms it. The same sync with an image that lacks
  the adapter produces an identical database, so registering it refuses nothing and
  strips nothing.

**Relation to D10.** Same family: there the digest cannot tell "new to the world" from
"new to us because the source was down". Here it cannot tell "this employer has no
openings" from "we stopped looking at this employer a month ago" for the postings, but
unlike D10 the employer does appear, in the not-watched list.

**For the operator, as alternatives and not recommended.** Correct the identifier on
the original platform, which is what failed with the 404; or write the adapter for the
second platform, which this build does not have (D5 records that), so that source
cannot be verified into use until it exists; or decide the 152 are stale and close
them deliberately; or leave it, since the employer is already listed as unwatched and
the gap is visible. Each is a decision, and this entry takes none. There may be
other employers in the same state; the operator would know.

**The operator's decision, 2026-11-30: write the adapter for the second platform.** Of
the four alternatives this is the longest and the only one that ends the state rather than
tidying its symptoms: that employer's second source is already registered and verified
into nothing because this build has no adapter for its platform, and the same adapter
would serve any other employer on it. It is a window of its own, with its own council,
and it is not started by this entry.

**What this decision does not do, stated so it is not mistaken for closed.** The 152
postings stay counted and listed as open until that adapter exists, is verified and polls
once - weeks, not days. The two cheap interim measures stay available and were not chosen:
correcting the identifier on the original platform, which would close the 152 by itself at
the first `ok` poll, and closing the 152 deliberately. If the wait turns out to be long,
the second one costs one command.

The employer is deliberately not named, because this repository is public; the
identifying detail is in the operator's own notes.

*(2026-12-25: the rule of ADR-0022 is built. It is not deployed and has not run on the
production database, so the hole described here remains until it is. What exists: `vedetta/noroute.py` and two tables,
`no_route_event` and `no_route_notice`; a restore step before the polls and an end step
after them in every run; the digest blocks TO BE ENDED, "ENDED, NOT CLOSED" (one block),
RESTORED, HELD and NO-ROUTE RULE FAILED; the dashboard table "To be ended (no route)"; the label "Ended:
no route" on postings; the `no_route` account in the agent interface; and the settings key
`no_route.enabled`. The values are the ones the record gives: 28 run days of notice and a
limit of 750 postings in one run. The documents that describe it are `data-model.md` (the
two tables and a fifth reconciliation rule) and the sources runbook, section 3.2. The three
shapes the record leaves unfixed are still unfixed.)*

*(2026-12-28: the rule has been running on the scheduled run since 2026-12-26, switched
on (`vedetta/noroute.py`, `switched_on`). On the scheduled run
of 2026-12-27 it listed five employers without a route as "to be ended", ended nothing
and restored nothing. That is what it is built to do this early: an employer is ended
only after it has been listed on 28 distinct dates of finished scheduled runs since its
last poll (`WAIT_DAYS`), and then at most 750 postings in one run, all or nothing
(`LIMIT`; `vedetta/noroute.py`, `close_out`). So the hole described here stays open on
purpose until those dates have passed, and the three shapes the rule does not cover stay
open too: employers switched off as a whole, sources removed from the watchlist file, and
sources that are enabled and verified but silent, refused or failing.)*

### D18 — A supranational area arrives where a country is expected, and no rule can name it **open, found 2026-12-07**

Numbered 18 on purpose: D16 and D17 are taken on other branches, and two entries with
one number would be worse than a gap.

Found while writing the Ashby adapter, and it is a real value and not a hypothetical:
one posting on the platform's own demo board carries
`address.postalAddress.addressCountry = "European Union"`. It is not a country.

Measured: `location_verdict("European Union")` returns `('unknown', None)`, and
`"Remote, European Union"` is judged *acceptable* with the reason
`remote, country unstated`. The fragment is **kept** as a place and not dropped, so
nothing is hidden and the direction is the safe one — but a profile that wanted to
exclude the EU as a whole could not express it, because the vocabulary of regions
(`places.py`) has no entry for it and the exclusions match country names.

This is not the adapter's to fix: the adapter's job is to carry the platform's own
words through, and it does. The fix belongs in the places vocabulary, and it should be
decided rather than guessed — whether `"European Union"` should expand to its member
states (so an exclusion of one member catches it) or become a region of its own that a
profile can name. The two readings give opposite answers for a profile that excludes
one member state and accepts the rest, which is why this is written down instead of
quietly chosen. Adjacent to B2b and to D7, which fixed the mirror-image mistake of
reading a word inside a place name as a country code.

### D5 — A live `greenhouse` source had the wrong identifier **done 2026-11-28: closed by configuration, and the employer is now reported as unwatched**

Reported from the operator's production watchlist: the source failed on every run with
`board 'example-aspen' not found (404)`. The message is the one the adapter raises for a
404 (`vedetta/adapters/greenhouse.py:42-47`), recorded as an `error` poll
(`run.py:134-138`), so it was a daily failure line in the digest. This was
**configuration, not code**: the identifier was wrong, not the employer quiet.

**How it was resolved**, verified against production on 2026-11-28. The greenhouse source
was **disabled**, and its last error poll was run 60; production is now well past that, so
the daily failure line is gone. A replacement source was added for the same employer on
`ashby`, and left **unverified** — `verified_on` is NULL.

That last detail is the part worth recording, because it is the project working as designed
rather than a second defect. `active_sources` requires `enabled = 1 AND verified_on IS NOT
NULL` (`run.py:58-64`), so an unverified source is never polled: it produces no error line
and no empty poll. It does not therefore go quiet. The employer now has no source that is
both enabled and verified, so `unwatched` lists it (`run.py:68-84`), and that list reaches
both the digest (`digest/render.py:198-201`) and the dashboard (`web/app.py:275`,
`templates/dashboard.html:59`). Its docstring states the rule this satisfies: *an employer
we cannot watch must appear as 'unwatched', never as 'nothing new'.*

**What is still open, and it is not D5.** Watching this employer again needs either a
correct `greenhouse` identifier or an **`ashby` adapter**, which does not exist in this
build. Until one of the two, the employer stays correctly listed as unwatched. A source
whose platform has no adapter *is* handled — `run.py:100-112` records an error poll saying
the build is out of date rather than blaming the employer — but that branch is never reached
while the source is unverified.

### D6 — A kept `seniority-threshold` is not compared with the threshold again **done 2026-11-29: a kept numeric label's stored figure meets the rule's current `compare` again, and goes when it no longer passes**

Found by the independent review of P4. For a posting without a row in `posting_text`,
`relabel` keeps the labels its body gave (rule B, `vedetta/run.py`, `relabel`, point 3).
`_kept_label` (`run.py`, below `relabel`) carries the old `value` and rewords the label
as the rule is now, but does not compare that value with the current limit. Raise
`max_years_experience` (the `profile` block of `rules.yaml`) and `seniority-threshold`
stays on those postings even where the stored value is now at or under the new limit.
Lowering it does not add the label either: since P4b a rule that reads the body is not
judged without a text at all, and `seniority-threshold` is `field: body`.

Not fixed in P4b, on purpose: one cause per patch. Today the rule is not in
`exclude_if`, so the effect is on the score only, and no posting is hidden by it. It
becomes a hiding bug the day `seniority-threshold` goes into `exclude_if`. The repair
would re-apply `compare` to the kept `value` - for the removing direction only, which is
the one the stored value can decide.

**Closed 2026-11-29, on branch `d6-soglia-tenuta`.** The paragraph above is still the right
account of what the code did. What it does now is below. The "becomes a hiding bug the day
`seniority-threshold` goes into `exclude_if`" sentence has since been **measured** on a copy
(see the hiding direction below). The direction is this: the defect hid 26 postings that
should have been visible, and the fix makes them workable again. That is at limit 8 only;
at the live limit of 2 it is zero.

*What was built.* `RuleEngine.judge_figures` and the public `RuleEngine.above_ceiling`,
lifted out of `_evaluate_numeric`, so a kept label reads as the engine would have written it
**by construction** and not through a second copy of the comparison in `run.py`; and
`run._stored_figure`. `relabel` now has four outcomes, decided in this order: a rule with no
`extract` takes the old path and moves no counter; a value that is not a figure is kept and
counted `kept_uncompared`; a figure above the rule's current `ignore_above` is kept, reworded,
and counted `kept_above_ceiling`; anything else goes to `judge_figures` and is dropped and
counted `dropped_by_compare` when it no longer passes. **The ceiling is tested before the
comparison** because `judge_figures` reads the limit first: the other way round, a figure
above the ceiling with the limit missing would be dropped, and it must be kept.

*The operator's decision of 2026-11-27, and its price.* A stored figure **above the ceiling
is kept and counted**, not dropped. The replica count of such rows is **zero**, so keeping
costs nothing today and stays reversible, while dropping could take a gate from a body that
also held a real, lower requirement, and that body is gone. The price, which a test states:
a textless posting keeps a `"40"` where its twin **with** a text has no row at all, because
the engine discards the implausible figure.

*One-way.* A dropped label takes its stored figure with it. Lower the limit back and these
postings are in the "absent" state, which cannot be decided without a body, so the label does
not return; a posting with a text gets it back. The only undo is a database backup taken
before the relabel.

*Three ways a stored figure can be dropped wrongly, and nothing detects any of them.*
(a) A figure judged on the **title alone** by a relabel from before P4: `label` records no
provenance. (b) A figure stored under an older `extract` or a **lower ceiling** than today's,
so the maximum the engine would find in the body now may be another number. (c) A rule whose
**`field`** widened from `body` to `all`, which brings the title's figures into the maximum.
The live `seniority-threshold` is `field: body`, so widening it is the edit that would set
(c) off. This is a **release risk**, not an open measurement: it is a permanent limit.

*Measured evidence.*

- Suite **681 passed, 4 skipped, 4 xfailed**, from a baseline of 660 at `e218112`. 21 new
  tests: 17 in `tests/test_relabel.py` and 4 in `tests/test_years_rule.py`.
- **The engine split changes nothing.** Two independent comparisons loaded the previous
  engine and the new one side by side; the wider one covered **1,319,472 cases** (operators
  `gt`, `lt`, equality, absent and unknown; ceilings absent, `None`, 0, 5, 25, 24.5, -1,
  booleans, infinities, a string and `nan`; `compare.value`; `compare` absent and
  `compare: {}`; exception types compared alongside results) with **0 differences**.
- **On the live configuration the patch drops nothing, measured on the replica.** Of the
  **1,136** `seniority-threshold` labels on postings with no `posting_text` row, **0** are
  above the ceiling of 25, **0** are unparseable, **0** are at or under the live limit of 2,
  and **1,136** are above it. Values run from 3 to 18.
- **One real run** on the replica (run 78, `finished`): 170 new postings, **all 170 with a
  text row**, so the textless set did not grow; `triage` and `triage_event` untouched; 35
  polls `ok`, 0 `error`. A replay of the previous engine and the new one over the stored text
  of run 78's 170 postings **and** of runs 74-77's 497 postings gave **0 differences** against
  each other and against the stored labels, across every rule, including 230 years-rule
  labels with figures from 3 to 20.
- **Copy against copy at the live configuration:** zero differences between the two codes in
  `label`, `posting`, `posting_skill` and `posting_place`, and in every other table.
- **The defect reproduced on real data**, with the limit raised to 8 on throwaway copies
  only: **N = 935** labels are at or under the new limit, **160 of them at exactly 8**, which
  exercises the `gt` boundary. The old code keeps all **935**; the new code drops **exactly
  those 935**, checked by identity of posting ids and not by count (the identity check is
  the measured part); `dropped_by_compare` = 935 is **inferred**, see below; label totals
  59,674 un-relabelled, 56,387 old, 55,452 new; **0** differences on
  postings that have a text.
- **The hiding direction measured**, with the limit at 8 **and** `seniority-threshold` added
  to `exclude_if` on copies only: under the old code all **935** are excluded by that gate;
  under the new code none is, **26** become workable with `blocked_by` NULL and **909** stay
  excluded by other rules; for all 935 the new `blocked_by` is the old one minus that one
  explain; `posting` differs on exactly those 935 ids and `workable` on exactly those 26;
  `posting_skill`, `posting_place` and `is_pipeline` do not move.

*What the evidence does NOT establish.*

- At the live limit the three printed counts are 0, 0 and 0, so they **cannot tell "compared
  and kept" from "never compared"**; only the raised-limit comparison shows the comparison
  branch runs.
- The `kept_uncompared` and `kept_above_ceiling` branches are **never exercised on real
  data**, because there are zero such rows; only unit tests cover them.
- Only one numeric rule exists and its operator is `gt`, so `lt`, equality and a missing
  limit are **not** exercised on real data.
- The plan's Risk 3 case, a numeric rule with `kind: cluster` setting off `no-target-track`,
  is still **untested on real data**, because no such rule exists. What was shown is the
  general mechanism: a dropped numeric label moves `workable` and `blocked_by` only where its
  rule is in `exclude_if`.
- The **one-way property is not demonstrated on real data**.
- **Every real-data figure was measured on the replica, not on production**, including the
  zero-above-the-ceiling count the operator's decision rests on. The replica is production
  plus local runs, so the figures are close but not the same database.
- **The hiding magnitude depends on the limit.** The 26 postings that stop being hidden is
  at limit 8 with the rule in `exclude_if`; at the live limit of 2 it is **zero**.
- The three printed counts were **not captured to a file**, so "935 dropped, 0 kept
  uncompared, 0 kept above the ceiling" is **inferred** from the database changes and the
  bucket's shape, not read from saved output.

*Corrections to the record.* This project never rewrites history, so errors in commit
messages are corrected here, by a later commit.

1. Commit `1835aba` says "ventuno mutazioni ... diciannove diventano rosse, due no". The table has
   **22 rows** and **three** do not go red: the two gaps and M18, which is **equivalent**
   (both engines share the same `profile`, and `judge_figures` takes the rule as an
   argument) rather than vacuous.
2. The same message describes mutation **M14** as "quasi tutti sulla via del run" and says
   the test meant to catch it goes red at its precondition. Measured: **8 of the 14 reds are
   engine unit tests** failing at real assertions, and **all six** relabel tests under M14
   fail at **preconditions**, not just one, so no relabel assertion is reached under M14 at
   all. The variant confined to the `relabel` path, M14r, is what makes a relabel assertion
   bite.
3. The same message's **M4** row counts 8 reds without saying that one of them, T6, fails at
   a **precondition** rather than an assertion.
4. Commit `fc170f4` says the counter mutation "in produzione leggerebbe 5.128". It would
   read **315**: that mutation counts in the branch for rules **without** `extract`, which
   is reached by the 315 kept labels whose rule has no `extract`. 5,128 is every `rules`
   label on a textless posting, and 3,677 of those are not kept at all because their rules
   are `field: title`. The figure in `vedetta/run.py`'s `_kept_label` docstring is correct
   (5,128 / 1,451 / 1,136 / 315 / 3,677) and must not be changed.

### D7 — A word inside a place name is read as a country code **done 2026-11-13: CA, DE, IL and IN are a country only glued to a city**

Found while closing D1. `places._places_in` looks every word of a fragment up in
`ALIASES` (`vedetta/places.py`, the token loop), and `ALIASES` holds two-letter country
codes (`:81`, `:88`, `:90`). So "Ciudad de Mexico" yields Germany from `de`, "San Mateo,
CA" yields Canada, and a list of US states yields Israel from `IL` and India from `IN`.
These are the false votes behind 21 of D1's 27 ties on production, and they also
put the postings themselves into the Germany, Canada, Israel and India filters. Whether
they reach a location exclusion has **not** been checked. One cause per patch: not
fixed with D1.

**They did reach the verdict, in the direction that lets postings in.** Germany is in
the EU, so a `de` that is a preposition ("Distrito Capital de Bogota, Colombia") or
Delaware ("USA, DE, Remote") made the posting acceptable as "EU, via Germany". The other
three countries are all excluded by the live profile, and best-verdict-wins meant they
could only add an exclusion where nothing else had a verdict.

**Closed.** `ca`, `de`, `il` and `in` are no longer in `ALIASES`
(`vedetta/places.py`). They count as a country only glued to a city by a dash,
"CA-Toronto", "IN-Bengaluru" - the "GB-London" shape, where a leading code cannot be a
state or a word (`COUNTRY_ONLY_WHEN_GLUED`, used in `extract`). Elsewhere `CA` and `IL`
stay as unrecognised places, and `in` and `de` join `NOISE` as the prepositions they
are: without that, "Remote in Canada" became a place called "In Canada" and lost its
country. The short codes that collide with nothing (`us`, `uk`, `gb`, `nl`, ...) are
untouched.

Measured on the production copy (16,933 postings with a location), against the code
before the patch, with the live profile:

- 594 postings lose Canada, Germany, Israel or India from their places. In 512 nothing
  else in the posting said that country (599 invented countries: Canada 266, Germany
  204, Israel 99, India 30). The other 82 were real uses - "Bengaluru, KA, in",
  "Berlin, BE, de", "Toronto, CA" - and every one also names a city the table places,
  so the country is still inferred and the verdict is unchanged. Stated beforehand as
  927 / 202 / 85 / 8; those counted occurrences of the codes, these count postings
  whose places actually change.
- **153 verdicts change, every one from acceptable to excluded; none in the other
  direction.** All 153 were acceptable as "EU, via Germany" and are now judged on the
  country they name: Colombia 77, Chile 24, Panama 18, United States 13, Mexico 7,
  South Korea 4, Australia 4, Brazil 3, Argentina 3. 47 are open; **all 47 were
  already `workable=0`** for another gate, so the default view does not change. 4 had
  `workable=1`, all closed (Example Alder: two in Seoul, two in Mexico City). None has a
  triage decision.
- Place tree: 21 places recover a parent (San Mateo and five state codes under the
  United States, Ciudad Mexico under Mexico, Distrito Capital Bogota under Colombia,
  ...), 4 lose one: Republique Coree, which was under Germany, and KA, MH and UP, which
  were under India by co-occurrence with the "in" now gone. Translation pairs found by
  `dedupe`: unchanged.

Not fixed, same family, one cause per patch: `be` is Belgium in "Berlin, BE, de" (the
Land of Berlin, 23 postings) and Italian province codes collide too ("Cuneo, CN, Italy"
is China, "Frosinone, FR, Italy" is France). Measured, none changes a verdict today,
because each posting also names its real country or city. And "Chicago, IL & New York"
now yields a place called "IL New York", because `&` does not split.

### D8 — A deferred posting can be starved for ever: the budget is spent on an entry that never becomes known (widest on the sitemap)

Found while writing D3 Window 1. Past the detail budget the sitemap adapter leaves a new
posting out (`sitemap.py:128`) and the poll carries a deferral note
(`vedetta/adapters/base.py:268-293`). That part is the same for all three adapters with a
budget, and normally the backlog drains: an entry whose advert is read becomes a known key,
so the queue moves forward one pollful at a time.

**It can fail to drain on all three, and what differs is the exposure.** The shape is always
the same: budget spent on an entry that never becomes a known key, so it is re-read on every
poll for ever and starves everything behind it - not merely until the inflow slows.
`known_keys` reads the `sighting` table (`run.py:88-89`), and a sighting is recorded only
past `reconcile` (`run.py:507`); when `reconcile` returns no posting id the caller
`continue`s before it (`run.py:504-506`).

**On Workday and SmartRecruiters the opening is narrow**: an entry with a path but an empty
title. The budget is spent at `workday.py:122` and `smartrecruiters.py:72`, before the detail
is read, and `reconcile` returns `(None, False)` for an item with no title
(`run.py:240-244`) - deliberately, because an empty title used to be read as a re-sighting
and a real new opening vanished without a trace. So such an entry spends budget on every
poll and is never recorded. The plan names this exception at
`.council/final-plan-D3-corpo-mai-letto.md:192-193`.

**On the sitemap the opening is wide**, which is why it has its own entry. `spent += 1` is
counted at `sitemap.py:130`, *before* the page is fetched at `:131`, and `_read_detail`
returns `None` on a transport error (`sitemap.py:325`), on a non-200 (`:328`) and on a page
carrying no `JobPosting` markup (`:352`). **Any** URL in one of those three states spends
budget and is never recorded - no malformed entry needed, just a page that does not answer or
does not carry the markup. The narrow opening above applies here too, as a fourth state:
`title=(item.get("title") or "").strip()` (`sitemap.py:340`), so markup with an empty title
is dropped by the same `reconcile` rule. A handful of URLs in any of the four states, at the
head of a large sitemap, can stop the rest of the board being read at all.

The symptom is a poll note that recurs with a count that does not fall - but note that the
count **can** fall while a subset starves for ever, so a falling count is not proof of
health. The query that finds the notes is

    source_poll.note LIKE '%not read and not recorded on this poll%'

The budget itself - 150 on a source seen before, `None` while seeding (`run.py:134`) -
is out of scope of
Window 1 and unchanged. See D3 for the rest of what is still open there.

### D9 — A retried advert writes one note per advert, undeduplicated: ~150 notes and ~16 KB in a single `source_poll.note` **built 2026-12-30, not deployed: one note per poll sums the retried requests**

Found in the review of D3 Window 2. `retrying` writes its retry note with `self.note(...)`
(`vedetta/adapters/base.py:403`), which **appends**. Its neighbour `refused()`
(`base.py:246-266`) does the opposite: it keeps one note at a remembered index and rewrites
it in place, so N refusals become one line with a count and two examples. The retry note has
no such collapsing, and until Window 2 that barely showed - the only thing retried per poll
was the listing, one request, so at most one note.

**Window 2 routed the detail read through `retrying` on SmartRecruiters too**
(`smartrecruiters.py:181`; Workday's has gone through it all along, `workday.py:324`), and a
poll reads up to one advert per new posting. The note count is now bounded by the detail
budget rather than by one.

**Measured** on a 20-advert SmartRecruiters board whose every advert answers 503 twice and
then 200: **60 requests, 20 notes, 2,188 characters of note and 90 seconds of sleeping**,
where the same board before the patch was 20 requests, no notes and no sleeping. At the
production budget of 150 (`run.py:134`) that is **~450 requests, ~150 notes, ~16 KB in the
single `source_poll.note` column** - the notes are joined with `"; "` into one value
(`run.py:170`) - and **~11 minutes** asleep on one source. Honouring a `Retry-After` up to
`BACKOFF_CAP` of 20 seconds (`base.py:88`, applied at `:107`) puts the worst case near
**100 minutes** on a single source. The arithmetic is per advert: three attempts, two
sleeps of 1.5s and 3.0s, one note of about 109 characters.

**This codebase has already recorded this exact failure twice**, both times as a notice
nobody finishes reading: six copies of one sentence, 1,100 characters for one fact
(`base.py:231-234`), and the 18 November 2026 Example Spruce poll whose seven adverts each
wrote the same line (`base.py:341-344`). `refused()` exists because of the first of those.
It also sits against the retry budget's own justification (`base.py:83-85`), which reasons
about forty employers polled in series with one slow listing each, not about 150 adverts per
employer.

**The fix is `refused()`'s pattern applied to the retry note**, and it **changes Workday as
well as SmartRecruiters**, because both adapters' detail reads now share that writer - so it
is not foldable into a SmartRecruiters change and **needs its own window**.

**What that window costs, measured rather than guessed.** An earlier version of this entry
said the suite asserts the present single-advert wording at
`tests/test_retry_and_user_agent.py:113` and `:129-130` and that the window would have to
move those assertions. **That is false.** The prescribed fix was implemented and measured:
the suite stays at **634 passed** with both assertions untouched, because a `refused()`-style
dedup keeps each request's sentence **verbatim** as an example, so `notes[0]` still contains
"the retry is what produced this listing" and "the attempts were spent". On the same
20-advert flapping board the flood drops from **20 notes and 2,188 characters to 1 note of
249**.

So nothing has to be moved. What is **missing** is the other thing: **no test in this suite
asserts the note *count***. Removing the retry-note write turns eight tests red, every one of
them on the note's *text*, and none on how many notes there are - which is exactly why the
flood could arrive unnoticed. That window has to **add** such an assertion, not move one.
*(2026-12-30: added. `tests/test_retry_note.py` asserts one retry note for 150 retried
requests and for a flapping board read through both detail reads. One existing test did
pin the count: the Eightfold detail that answers 503 every time asserted two retry notes
for two adverts, and now asserts the one summed note.)*

And one constraint on its implementation, since the shape is load-bearing: the 503 case of
`test_an_advert_that_answers_a_non_200_keeps_that_status` asserts that one note exists, that
it names the status and that it names the posting's platform key. Those three survive a dedup
that keeps verbatim examples; a dedup that summarised the statuses away would break them.

The query that finds the floods:

    source_poll.note LIKE '%the advert %answered%'

An earlier version of this entry greped for `the attempts were spent and this is the answer
we kept`, which **cannot find the scenario this entry is built on**: `_retry_note` has two
branches (`base.py:349-353`), and a 503, 503, 200 advert writes the other one - "before
answering 200; the retry is what produced this listing". Both branches share
`f"{what} answered {tried}"`, so the anchor above catches either.
*(2026-12-30: on polls written after the change below, the anchor finds the one summed
note only when one of its quoted examples is an advert's, since the note quotes the first
request of each kind and the listing may come first. A poll's summed note is found
whatever it quotes with `source_poll.note LIKE '%retried requests are summed here%'`; a
poll with a single retried request still writes the old sentence, which the anchor above
finds as before.)*

Out of scope here, and noted so it is not mistaken for part of the fix: whether an advert
should be retried at all, or only the listing, is a question about politeness and poll
duration rather than about the record. See D3 for the rest of what Window 2 left open.

*(2026-12-30: built, `refused()`'s pattern as prescribed above, in `Adapter._retried`
(`vedetta/adapters/base.py`); not deployed. `retrying` records each retried request it would
have noted, and the poll keeps ONE note for them, created at the end of `notes` by the first
and rewritten at that index afterwards. One request recorded: its `_retry_note` sentence,
byte for byte as before, so the three assertions of
`test_an_advert_that_answers_a_non_200_keeps_that_status` hold untouched. Two or more: "N
retried requests are summed here: R answered 200 on a retry, K kept an answer that was not
200. For example: ...", both counts always printed, then the verbatim sentence of the first
request of each kind whose count is not 0. The two kinds are never merged, and "the retry is
what produced this listing" appears only inside the sentence of a request whose last answer
was 200. A refusal keeps its own note, a request whose last attempt raised leaves no retry
note, and the poll's first bare-429 re-ask answered 200 stays unsaid and uncounted
(`_worth_saying`, unchanged); `incomplete` is still never set by a retry. The change sits in
`base.py` alone, so it reaches every caller of `retrying`: the Ashby, Eightfold,
SmartRecruiters and Workday adapters. A summed note is its fixed words, two counts and one or
two quoted sentences however many requests it counts, so its length depends on the references
it quotes: on 150 retried adverts whose quoted description ("the advert at ...") is 39
characters long it is 244 characters when all answered 200 on their third attempt and 383
when a third ran out. The sleeping this entry measures is unchanged: the change is about the
record, not the requests.)*

### D10 — The digest cannot tell "new to the world" from "new to us because the source was down"

`example-oak`, `example-rowan` and `example-pine` (Workday boards) failed on **every
run from 64 to 77**, fourteen consecutive runs and roughly two weeks: all HTTP 429 except
one transport `ConnectError` in run 66. Run 78 is their first successful poll since run 63.
About **130 of the 170** postings run 78's digest presents as new are therefore a two-week
backlog, and the digest gives no hint of it. The cost is concrete: a reader treats them as
fresh openings and some will already be filled.

**Correction (2026-11-29), and it is a correction of this entry's database, not only of
its diagnosis.** The figures above about run 78 (its first successful poll, its 170 new
postings, the backlog, and the digest count) were measured on the **replica**
(production through its run 76 plus two runs triggered by hand there; measured
2026-11-30, see D4's replica run), not on production, and the replica's run
numbering collides with production's. Production's run 78 ran at 2026-11-29 05:00:04Z on
schedule; the replica's run 78 was a run triggered by hand on a throwaway copy at 13:18
the same day, and the copy's numbering happened to land on 78 too. The paragraphs above
describe the replica's run 78. The 163 closures and the "another 24" below belong to the
replica's run 78 and were not re-measured on production here. The sentence "Run 78
closed 163 of those boards' postings once the boards answered" does not name a database,
and on production those boards never answered, so no such closure happened there: it is
a live example of what the method paragraph below is about. Measured on **production**,
runs 62 to 79 (counts and source identifiers only):

| run | started (UTC) | new | example-pine | example-rowan | example-oak | example-spruce | ok/err |
|---|---|---|---|---|---|---|---|
| 62 | 2026-11-15 05:00 | 38 | ok | ok | ok | ok | 35/0 |
| 63 | 2026-11-16 05:00 | 24 | ok | ok | ok | ok | 35/0 |
| 64 | 2026-11-17 05:00 | 176 | error | error | error | error | 31/4 |
| 65 | 2026-11-18 05:00 | 167 | error | error | error | error | 31/4 |
| 66 | 2026-11-19 05:00 | 0 | error | error | error | error | 0/35 |
| 67 | 2026-11-19 09:08 | 189 | error | error | error | ok | 32/3 |
| 68 | 2026-11-20 05:00 | 145 | error | error | error | error | 31/4 |
| 69 | 2026-11-21 05:00 | 207 | error | error | error | error | 31/4 |
| 70 | 2026-11-21 16:35 | 55 | error | error | error | ok | 32/3 |
| 71 | 2026-11-22 05:00 | 7 | error | error | error | error | 31/4 |
| 72 | 2026-11-23 05:00 | 14 | error | error | error | error | 31/4 |
| 73 | 2026-11-24 05:00 | 180 | error | error | error | error | 31/4 |
| 74 | 2026-11-25 05:00 | 169 | error | error | error | error | 31/4 |
| 75 | 2026-11-26 05:00 | 137 | error | error | error | error | 31/4 |
| 76 | 2026-11-27 05:00 | 103 | error | error | error | error | 31/4 |
| 77 | 2026-11-28 05:00 | 84 | error | error | error | error | 31/4 |
| 78 | 2026-11-29 05:00 | 29 | error | error | error | error | 31/4 |
| 79 | 2026-11-29 22:41 | 19 | error | error | error | ok | 32/3 |

What this changes, point by point; each corrects an earlier claim in this record or adds
an observation:

1. **The three boards are not dead, they are refused with HTTP 429.** On run 79
   `example-rowan` has `outcome=error`, `http_status=429` and a note of one request refused
   with 429 and no `Retry-After`, "the listing at offset 0", the very first listing
   request; `example-oak` is the same, offset 0; `example-pine` is the same at
   offset 60, so it reads part of the board before being throttled. The same shape was read
   on runs 78 and 70. A 429 with no `Retry-After` is what the adapters already handle by
   deferring rather than retrying.
2. **It is sixteen consecutive runs, not fourteen**: 64 through 79, the last successful
   poll at run 63 (2026-11-16). "Run 78 is their first successful poll since run 63" is
   true of the replica only; on production the three boards have not answered since run
   63.
3. **The operator was told sixteen times, not fourteen.** On production `digest_sent` is
   1 on all sixteen of runs 64 to 79. The earlier "thirteen of fourteen, run 77 unsent"
   is the replica, where a manual run does not set the flag.
4. **Production's run 78 brought 29 new postings, not 170.** The claim that about 130 of
   170 were a returning two-week backlog is a replica result. That backlog has **not
   arrived in production at all**. The real question of this entry is untouched: the
   digest cannot tell "new to the world" from "new to us because the source was down",
   and when the three boards do come back the question becomes live.
5. **Run 66 was a total outage on production**: 0 ok, 35 errors, 0 new postings. It
   still delivered a digest, and its own "sources failed" signal was the entire content.
6. **Observed, no conclusion drawn.** Since the throttling began at run 64,
   `example-spruce` has answered `ok` on all three runs started outside the 05:00 UTC slot
   (67 at 09:08, 70 at 16:35, 79 at 22:41) and `error` on all thirteen runs started at
   05:00. Before run 64 it was `ok` at 05:00 too. The other three sources fail off-slot as
   well, so this distinguishes `example-spruce` from them and says nothing about them.
   **Decided 2026-11-30: the operator moves the scheduled hour to roughly 22:40 UTC**, one
   of the three hours at which that source actually answered, rather than to an untested
   hour nearer the present slot. Two consequences accepted: the digest is composed at night
   and read the following morning, and the move is a change to when every one of the 35
   sources is polled, not only that one. It is therefore **not** to be made in the same
   run as D4's release - a moved hour and a new writer of `posting.raw` in one run are
   two causes for one effect - and the prediction for the first run at the new hour is
   to be written down before it starts, the way D6's step 9 was.
7. **Production's own figure for the set the 418 describes.** The 418 below is correctly
   labelled as the replica's count ("Measured on the replica"); what was missing was
   production's figure for the same set, which nobody had measured until now. Measured
   on production after run 79: **581** open postings whose latest sighting is run 63,
   the last run in which the three throttled boards answered, all 581 from the four
   Workday sources. **733** open postings have no sighting at all since run 64: the 581
   plus **152** whose latest sighting is run 49. The open set has only three
   latest-sighting values: run 49 (152), run 63 (581) and run 79 (8,089), nothing in
   between. The throttling therefore explains **581 of 733** stale-open postings, not
   all of them.
8. **Open observation, not a diagnosis: 152 open postings last sighted in run 49.** They
   have been held open since run 49 and nothing in this record mentioned them. Their
   cause is not yet established, and no source is named for them here; they are a
   separate set from the 581 the throttling explains.

**Method, so it is not repeated.** Three times on 2026-11-29 a fact measured on the
replica was written into this record as a fact about production: the deferral notes "not
existing" (D3, decision 2), run 78's 170 new postings and its backlog, and the
thirteen-of-fourteen digest count. The 418 is not one of them: it names the replica in
its own sentence. **A fourth error of the same kind was made the same night while
writing this very correction**: the orchestrator instructed this record that the 418
needed correcting and had "four times" written. It never reached a reader, because it
was caught by going back to read the sentence it was meant to fix. A failure mode that
recurs inside the correction written for it is the evidence that the discipline has to
be mechanical rather than remembered. The replica is production through its **run 76**
plus **two** runs triggered by hand there - three with the run of 2026-11-30 - and **its
run numbering collides with production's at 77, 78 and 79**: that is what let one of the
errors survive a review, because "run 78" was true of both databases and meant different
things in each. The "plus one hand-triggered run" written here on 2026-11-29 was itself
wrong, and measured only on 2026-11-30: the replica is three days behind production, not
one. **A figure in this record should name its database and, where it names a
run, say which database's run.**

Two things so nobody "fixes" the wrong one:

- **Withholding the closures was correct.** While a source is failing, none of that
  employer's postings is closed, because `close_missing` only closes for an employer with no
  `error` and no `partial` poll on that run and at least one `ok` (an `empty` poll counts as
  healthy). Measured on the replica: **418** postings of those boards were last sighted in
  run 63 and were sighted again in run 78, fifteen runs later, and those boards had **zero**
  sightings in runs 64-77; they were held open through fourteen failed runs and were still
  live when the boards answered. (Another 24 were last sighted earlier, between runs 17 and
  60.) Run 78 closed 163 of those boards' postings once the boards answered. That is
  deliberate and documented in its own docstring (ADR-0012): a posting
  absent from one source while a sibling still returns data is a source fault, not a
  closure, and closing on a shortfall would retire an opening that is still live, the
  expensive direction to be wrong in. **Do not change that.**
- **The ingredients already exist.** `source_poll` holds every poll's outcome per run, so
  "this source's previous successful poll was fifteen runs ago" is a query, not new
  plumbing.

**Two further decisions by the operator, 2026-11-30, both about the 429 itself rather than
about this entry's defect.** First, **measure whether the refusal is per address or per
board**, read-only, before anything is changed: all three are the same platform, all three
are refused at the very first listing request, two at offset 0 and one at offset 60, which
is the shape of one throttled address rather than three independent boards. If it is the
address, no backoff fixes it and the honest remedies are spacing the requests or accepting
the refusal - so the measurement comes before any change, or the wrong thing gets fixed.
Second, **raise the signal in the digest**: the failed-sources line is to say how many
consecutive runs each source has been failing, so that sixteen identical digests stop
reading as one. No test asserts that text today, so the change carries its own test.
**Built on 2026-12-07; see D16 below.** The first decision's measurement is in the
changelog: the refusal is per address, not per board.

**The operator's decision, 2026-11-30: build the full distinction, per posting.** Not the
cheap form - a note on the source saying how many runs its last successful poll is behind -
but the per-posting one, which carries into the digest whether an advert is recent or part
of a backlog, crossing `published_at` with its source's poll history. It is a window of its
own, with its own council, and it is not started by this entry. Two things that window has
to settle, because they are the whole risk of the choice: `published_at` is not equally
trustworthy across the platforms, so part of the gain is uncertain and the window must say
what it does where the date is missing or wrong; and the digest's rendering changes, which
no test covers today.

An operator matter, not part of the defect: the digest **does** report source health. The
three boards were listed as FAILED in all fourteen digests; the count the digest printed was
4 on ten of them (a fourth source, `example-spruce`, was also answering 429), and 3 on runs
67, 70 and 77. Run 66 is a different event and not to be folded into the same sentence: all
35 polls failed, a total outage where no source answered. The digest was composed on all
fourteen runs and listed those boards as failed in all fourteen, and a delivery is recorded
for thirteen of them (runs 64-76), run 77 being the local manual run on the replica. What
is missing is the consequence for the list of new postings. Found while checking run 78 for
D6, and not D6's.

### D16 — A silence that lasts was reported as today's failure **done 2026-12-07; this is D10's second decision of 2026-11-30, built; in production since 2026-12-07**

This entry does not propose anything new. D10 records two operator decisions of
2026-11-30 about the 429 itself, and this is the second of them, carried out:

> **raise the signal in the digest**: the failed-sources line is to say how many
> consecutive runs each source has been failing, so that sixteen identical digests stop
> reading as one. No test asserts that text today, so the change carries its own test.

It was reached from the other end. The operator asked to resume with the scheduled-hour
move, the first step was to re-measure its premise instead of acting on it, the premise
had gone, and following the 429 instead led back here.

**Measured read-only on production on 2026-12-07, after run 87. Counts, run numbers and
platforms only: no employer is named.**

**D10's first decision was already answered, and the answer rules out most remedies.**
It asked to measure whether the refusal is per address or per board before changing
anything. The changelog carries the result: from a different address all 35 sources
answer `ok`, including the three that production has been refused by. **The refusal is
per address, not per board.** So the honest remedies are the two D10 already names -
spacing the requests, or accepting the refusal - and **the client's own identity is not
the discriminator**: the same monitor, the same User-Agent, is served from one address
and refused from another. (An intermediate note in this session's working material had
guessed the User-Agent was the likely cause. That guess was wrong, and the measurement
that disproves it predates it. The User-Agent was not changed, and would not have
helped.)

**What was re-measured on 2026-12-07, and what it adds:**

- **86 of 86** 429 rows since run 64 carry no `Retry-After`, and a failed poll averages
  **868 ms** - the refusal arrives on the first request, so a run does not build it up
  as it goes. The adapter already treats such a 429 as a refusal and does not retry it.
- The four sources on that platform are the same ones enrolled on 2026-10-07: nothing
  was added at run 64.
- **The scheduled-hour premise has gone.** The decision rested on a clean split: `ok` on
  all three runs started outside the 05:00 UTC slot, `error` on all thirteen inside it.
  By run 87 that source had answered `ok` **inside** the slot in runs 81, 82 and 83
  (1-3 December, HTTP 200 with 178, 177 and 174 postings), then returned to 429. Inside
  the slot it now stands at 3 of 21, outside at 3 of 3 on three manual runs. Three
  successes on three consecutive days is not an hour effect. **No change was made to the
  schedule**, and the price never changed: the hour moves for all 35 sources and the
  digest would be composed at night. That decision needs retaking with these numbers.
- **581 postings are held open indefinitely**, and the arithmetic closes exactly:
  112 + 346 + 123 = **581**. `close_missing` closes an employer's postings only where
  every route for that employer is healthy, so a source that has stopped answering
  freezes its employer's postings open. **Correction to the earlier record**: they come
  from **three** of the four sources, not four. The fourth has 4 consecutive errors and
  answered in run 83; its 169 open postings are legitimately open.
- **No alternative route is known for any of the three.** Each has exactly one source.
  The 152 of D15 were different: that employer had a second route registered but never
  verified, which is why it showed as `unwatched`. One of the three does have its
  careers page on a host different from the refused tenant, and the `sitemap` adapter
  has 6 healthy sources, so a sitemap there would be a route inside the existing design
  - a new source, not new code. Discovery is a human step by design.
- **Counted while measuring, not diagnosed:** three sources are enabled but never
  verified, so by design they are stored and never polled. They belong to none of the
  three. They are three potential routes stopped halfway through discovery, and no
  document had counted them.

**The rule, and the limit written into it.** A source is reported as silent once its
last `SILENT_AFTER` polls hold no `ok`. `SILENT_AFTER = 10`. Every threshold from 1 to
25 was measured: 5 and 6 also take a source that had answered six runs earlier, **every
threshold from 7 to 24 takes exactly the three**, and 25 takes none.

The rule measures **silence, not its cause**. Refused, switched off, moved and broken
all look alike from here, so nothing that prints it names a cause: the digest and the
dashboard say for how many runs and show the last reason on record, and the reader
diagnoses. The word is SILENT, and a test holds down that no cause is named.

"No `ok`" and "consecutive errors" are not the same rule in principle - a source
returning `empty` or `partial` for ten runs is silent by the first and not by the second.
Measured, they are indistinguishable on production: on all 35 eligible sources the two
series have the same length, and since run 64 there is not one `empty` or `partial` poll.
The literal rule was implemented and the difference pinned by a test.

**Changed on 2026-12-08 by the operator's decision under D27: a `partial` poll is an
answer.** The count now stops at an `ok` or a `partial`; an `empty` still does not stop
it. The reason is D27's: a board read over several days, 150 adverts a day, is
`partial` on each of them, and the largest detail-reading board holds 1,409 postings
(2,730 at its largest), so nine or more short days in a row are reachable - and by the
old rule an error after them was printed SILENT for a source that had answered every
day. The test that pinned the literal rule is now
`test_an_ok_or_a_partial_breaks_the_count_an_empty_does_not`, and the digest and the
dashboard say "no ok or short poll for N runs in a row". The measurement above is
not moved by it: there was no `partial` poll on production in the stretch measured.

**The subject line too.** It counted every error as "N sources failing", so for 24 runs
it called a 24-run silence a failure, in the half of the mail that gets read. It now
makes the same split as the body. Leaving it would have created the defect this file
already records elsewhere: the two halves of one mail disagreeing.

**What was deliberately not done.** `close_missing` is untouched (ADR-0012, and D10 says
not to change it): marking a source silent closes nothing, because a source that has not
answered is no evidence that its postings closed - it would have closed 581 postings on
no evidence. The source stays in `verified_sources` and is polled every run, which is
how its return would be noticed. The schema, the adapters and the User-Agent are byte
for byte unchanged, so there is no migration.

**The gap this leaves open, on purpose.** `facets`, `insights` and the dashboard count a
posting as open on `closed_run IS NULL` alone and know nothing of this state, so the
postings of a silent source go on being listed as open. The same hole as D15, there for
a disabled source. Closing it is a separate decision, and it is written in the docstring
of the new function so the next reader does not have to find it.

**Known inconsistency, not in production and not pinned either way:** a source silent by
the rule whose poll today is `empty` or `partial` appears under Silent on the dashboard
while the digest files it under EMPTY or SHORT. It cannot arise today - there are no such
polls - and a test holds down that the digest prints it once and keeps its counts whole.

### D19 — An open posting with no recent evidence looked exactly like a fresh one **done 2026-12-07, deployed 2026-12-09**

The dashboard announced 8,668 open postings. A read-only census of production found
**733 of them that no run had returned for 24 or 38 runs**, from four employers, and
nothing in the interface told them apart: `facets.py`, `insights.py` and the dashboard
all filtered on `closed_run IS NULL` alone, and neither of the two signals that do
exist reaches a count. `run.unwatched` covers one of the four employers and
`run.silent_sources` the other three, so they are complementary rather than
overlapping — and **neither covers an employer that is itself disabled**, because
`verified_sources` requires `e.enabled = 1` as well (`run.py:62`).

The distribution decided the threshold rather than taste: 7,935 postings under ten
runs, **nobody between ten and nineteen**, then 581 at exactly 24 and 152 at exactly
38. A cliff, not a gradient, so `run.SILENT_AFTER` — already measured at every value
from 1 to 25 for D16 — separates the four with fourteen runs to spare. The rule reads
that constant where it lives instead of copying its value, and a test moves the
constant in both directions to prove the rule follows.

Built: a second figure beside the open count, a filter, and a tag per posting carrying
the number of runs. **No total changed**, and `facets.scope_counts(conn, Selection())`
returns what it always returned. The rule is one SQL fragment used by all three
callers, per posting and with no join — `posting` has no `source_id`, the only bridge
is `sighting`, and nothing indexes `sighting(posting_id)`, so asking after the route's
health would cost on every row of every list. The price is that the measure carries no
diagnosis: refused, switched off, unverified, moved and quietly withdrawn read alike.
Since 2026-12-23 `sighting_posting` indexes `sighting(posting_id)` (D47, built
2026-12-23, deployed 2026-12-24); the measure was left as it is.

Three limits, written down rather than fixed:

* the clock is **runs, not days**, so ten crashed runs or ten manual ones would flag
  everything. Deliberate: a failed run is still a run in which nobody saw the posting,
  and counting only finished runs would stop the clock through a stretch of failures —
  the direction in which a posting goes quietly unflagged;
* while a run is in progress, a posting it has not reached yet reads one run older;
* if an adapter declared a re-sighting for a key never recorded, `last_seen_run` would
  not move and the posting would be tagged while still being served. The code calls
  that an adapter fault and the poll notes it, and the error is in the safe direction:
  a tag too many, never a posting hidden.

Since D27 (2026-12-08): while a board's backlog drains for more than ten runs, the
postings whose adverts have not been re-read yet are counted in the "not seen lately"
figure. That is true - no run has seen them - and harmless: nothing is closed, and
they leave the figure as they are read.

### D20 — The runner's guard does not check re-sightings: a reused key and a shared fallback key still merge silently **open, found 2026-12-08**

Numbered 20 on purpose, with D21 to D30 after it: D17 is taken on another branch and
D18 and D19 are above, so these ten are the residuals of one piece of work, ADR-0020,
one entry each.

R1 (`boundary.py:154`) looks only at the items that are not re-sightings. Two things
therefore still merge with no error and no note. A new opening that reuses a key already
on record arrives as an item with a title, finds that key through `reconcile`'s first
rule (`run.py:345-354`) and is read as the old posting. And two postings carrying one
**fallback** key - Workday builds the key from the title when an entry has no path
(`_key`, `workday.py:362-382`) - with the same title, location and url are the same shape to R1
(`boundary.py:166-170` compares sets of shapes) and are merged, which is right if they
are copies and wrong if they are two openings. The second was inferred by a reviewer, not
measured.

Not fixed because both would need the guard to compare against what is recorded, not
only within one poll, and no case of either has been seen.

Workday's older gap against rule 4 (a missing title keyed `"None"`, an empty one skipped in silence) was closed on 2026-12-08 with Greenhouse's keyless rule: such an entry, and one whose title is only whitespace, is counted in one note with the listing `incomplete`, a listing of nothing else raises, and every key recorded before is unchanged (`_key`, `workday.py:362-382`).

### D21 — R1 can fail an employer for a run on a false alarm, on the platform whose listing repeats a posting **open, found 2026-12-08**

Workday's listing is read page by page with no deduplication
(`workday.py:180`), and a posting can appear on two pages when the board changes while it
is read. Exact copies are tolerated by R1. But a new posting is read through its detail
document, which replaces a location that is only a count (`workday.py:282-284`): if that
read fails for one of the two copies, the copies differ in location, R1 sees one key
carrying two shapes, and the poll is an `error` for that employer for that run.

It needs both coincidences - a repeated posting and a failed detail read of one copy -
and it clears on the next poll, since the keys it refused were not recorded. Transient,
and a failure that says what it saw. Left as it is because making R1 tolerant of a
location difference would open the very hole it exists to close.

### D22 — The guard is unproven on real data for the platform with the fallback key **open, found 2026-12-08**

All four Workday sources answered 429 on the record run of 2026-12-08, so none of them
produced a capture with items, and the guard has never been run on a real Workday
listing - the one platform whose key can be the fallback of D20 and D21. The record run
covered 35 sources; on the 30 whose adapter answered, the guard passed on all, and on
the 5 whose adapter raised it was not evaluated. Why they answered 429 is a separate
matter (D16 and the changelog entry of 2026-12-07); what this entry records is the
consequence for the guard. Whether R1 fires on a real Workday listing is therefore
unknown, and the way to find out is a record run that Workday serves, which is not a
code change.

### D23 — 150 of 2,744 past polls returned more items than sightings were written, and the dropped duplicates are not stored **open, found 2026-12-08**

Measured read-only on a copy of production while building R1. A sighting is unique per
run, source and key and is written with `INSERT OR IGNORE` (`run.py:436`), so an item
repeating a key costs nothing and leaves no trace. Whether any of the dropped copies
differed in content - which is what R1 would call a collision - cannot be known from the
data. None of the 35 captures of the record run has a repeated key, so today there is
nothing to compare.

What would settle it is a capture of a poll that has such a repeat, which is why the
captures are kept.

### D24 — A key that is neither text nor a number passes the guard **open, found 2026-12-08, no adapter emits one**

`boundary.py` compares keys as text (`:91-92`, `:169-170`), so a key that is a list or a
mapping is stringified and passes where the database would refuse it later; the poll then
fails as it did before the guard, with a less direct message. No adapter emits such a
key, and a test pins that a falsy id such as 0 keeps its key. Left for whoever writes an adapter
whose platform sends one: the right place is a rule 1 check in the guard that names the
type.

### D25 — The keyless rule: one keyless record served on every poll keeps that employer SHORT and closes nothing **open, the price of a choice made in arbitration**

Greenhouse, SmartRecruiters, Ashby and Workday skip a record without its key, count it in
one note and mark the listing `incomplete` (`greenhouse.py:62-100`, `smartrecruiters.py:51-96`,
`ashby.py:79-88`, `120-135`, `workday.py:88-99`, `127-142`), and raise only when every
record is keyless. A poll marked
incomplete is recorded `partial` (`run.py:296`), and `close_missing` closes nothing for an
employer with a `partial` poll (`run.py:534-535`). So a board that serves one keyless
posting on **every** poll reads SHORT every day, and nothing of that employer is closed
for as long as it lasts.

That was chosen over failing the whole board for one bad record, which would discard the
postings that are fine. On the 35 captures of the record run no posting on either
platform lacks its key, so nothing appears in the digest today. If it ever does recur,
the operator's options are to accept the daily line, or to make the adapter tolerate one
keyless record by name.

### D26 — Sitemap: dead pages are asked again on every poll, count against the detail budget, and a transient error counts as a dead page **open; the NOTE-or-FAILED question was decided on 2026-12-08: it stays a NOTE**

Three consequences of how the sitemap adapter treats a job page it read and could not
record (`sitemap.py:268-305`, `314-352`):

- **Asked again on every poll, and the note recurs daily.** Nothing is recorded for such
  a page, so the next poll reads it again; the note says so ("asked again next poll").
  That is the price of a note over a failure. It never marks the listing incomplete, on
  purpose: a recurring flag would stop that employer ever closing a posting.
- **Dead pages count against the detail budget of 150.** `spent` is incremented before
  the read (`sitemap.py:130`). More dead pages than 150 ahead of new ones would put every
  new page off, on every poll. This was already so; the notes now make it visible.
  **Since 2026-12-08 (D27) a poll that defers anything is `partial`**, so such a source
  would be SHORT on every poll, with a deferral note whose count does not fall, and
  would close nothing. Accepted by the operator that day as the visible symptom, with no
  exemption and no schema change; the repair is narrowing `job_url_pattern`. Measured:
  7, 14 and 4 such pages on the three sources, far below 150; a test pins the case.
- **A transient 5xx is a dropped page.** A detail page gets one attempt
  (`sitemap.py:322`, no `retrying`), so a single server error is counted with the dead
  ones for that poll and read again on the next.

Measured on the record run of 2026-12-08, sending no further request: three sources read
pages that yielded nothing - 7, 14 and 4 pages - and 21 of those 25 answered 410. One of
the three wrote no note at all before the change.

**Decided by the operator on 2026-12-08: the NOTE stays, not FAILED.** Two real runs gave
the same counts on the same three sources (7, 14 and 4 pages). The alternative and its
price stay on record. For a source that is established and whose
re-sightings keep the poll `ok` while none of the newly read pages translate, the
default built is a NOTE every day: never a false FAILED, but a site that drops its markup
shows only as a note. The alternative is FAILED above a count of untranslated pages:
louder, but a source whose pattern also matches pages that are not jobs would fail daily.
The fact that would reopen it is how many matched pages are persistently unreadable per
source; the figures above are the measurement so far.

### D27 — R3, key continuity: three limits **open, found 2026-12-08; the third done 2026-12-08, deployed 2026-12-09**

R3 (`boundary.py:201-238`, floor `:123`) records a poll `partial`, once, when a source has
keys on record, the poll returns at least two distinct keys and none is on record.

- **A small board that turns over completely in one day shows SHORT once** and closes
  nothing for that employer on that run. A higher floor would remove that and blind the
  rule on small boards; the floor of 2 is the minimum, and no past poll came near it.
  The floor stays as calibrated, the operator's choice of 2026-12-08, to be revisited if
  it proves noisy in production.
- **One surviving key disarms the rule.** A partial change of keys is not seen.
- **On a real change of keys on a board larger than the detail budget of 150**, the
  adapters that read details read 150 of the now-unknown postings on the first day and
  defer the rest. The poll is `partial` and closes nothing; on the second day the keys
  read are known, the poll is `ok`, and `close_missing` retires every posting not seen,
  which is about the board less 300. They reopened as their adverts were read
  (the `boundary.py` docstring said so until D27 was done); one whose title or location also changed
  stays closed and returns as new. Without the rule, the first day itself closes the
  board less 150.
  **Done 2026-12-08, by the operator's decision of that day (deployed 2026-12-09):**
  `Adapter.deferred()` sets `incomplete`, so a poll that left any advert unread is
  `partial`: the postings read are recorded, nothing of that employer is closed, the
  digest shows SHORT with the deferral note, which now says nothing was closed, and it
  clears by itself on the first poll that defers nothing. This covers the day after a
  key change and the day of one with a surviving key (second bullet), whose closures R3
  could not hold back. Measured read-only on a copy of production before building, on
  2,949 polls: no poll on record carries a deferral note, and the largest one-day intake
  of new postings on a detail-reading source outside seeding was 131, 29 and 17 by
  platform, so the rule would never have fired. **What remains:** the employer is SHORT
  for every day of a drain (about board / 150: nine days on the largest board today,
  1,409 postings, eighteen at its largest, 2,730), and a posting that really closed
  during a drain is closed only when the drain ends; a posting whose title or location
  changed with its key is still created as new and its old record closed at the end;
  a sitemap source with more than 150 matched pages that never become postings is SHORT
  every day (D26). A first reading (seeding) has no budget and never defers, so it never
  pays this price. SILENT no longer counts a short day (D16).
- **Found in review of the above, and fixed the same day (deployed 2026-12-09):** a poll
  that returned no items was recorded `empty` before `incomplete` was read
  (`run.poll`), and `empty` does not stop `close_missing` when a sibling source of the
  employer answers `ok`. Reachable on two real paths: a Workday board declaring a total
  of 2 (or 1) and serving none, a shortfall within `_tolerable`, whose note says
  nothing is closed from this poll; and an Ashby board whose every entry is keyless or
  unlisted, with at least one of each. Both would let the sibling close the board's
  postings. `incomplete` is now read first, so such a poll is `partial` (SHORT, with
  0 postings and the adapter's note), and an item-less answer the adapter does not
  call incomplete stays `empty`, closing beside an `ok` sibling as before. A first
  poll of this kind records nothing, so the source stays seeding, as an `empty` one
  did; and an item-less `partial` counts as an answer for SILENT (D16), which it is.

### D28 — R4, field drift: numbers taken by a rule, a weak body calibration, one blind spot, a cost that grows **open, found 2026-12-08**

R4 (`boundary.py:334-361`) notes when new postings lack a field the source always sent.

- **The thresholds are 5 and 1 (`boundary.py:84-85`), taken by the plan's rule - the
  smallest pair that fires on no past poll - and not from an edge in the data**: nothing
  fired in any of the twenty cells, so there was no edge to read. With a minimum of 1,
  one new posting lacking a field the last five had makes a note. Both numbers are the
  operator's to raise. No real drift has ever been seen, so the rule has never fired on
  real data. They stay as calibrated, the operator's choice of 2026-12-08, to be revisited
  if they prove noisy in production.
- **The body calibration is weak.** It was simulated on 381 of the 1,268 polls; the
  others include adverts that failed to load at first sight and were re-read later,
  which is the likeliest way a body goes missing.
- **A blind spot.** On SmartRecruiters the text always carries labels beside the title
  (`smartrecruiters.py:157`), so a missing advert is never judged missing; a test pins
  it.
- **Cost.** One query per poll over the `sighting` table, with no index and no schema
  change (`boundary.py:379-407`): 14.6 s for a whole run on a copy with 40 sources and
  724,076 sightings, and it grows with the table. The operator saw the figure and chose to
  build it as planned, on every poll. Since 2026-12-23 the `sighting_posting` index
  answers its grouping (D47, built 2026-12-23, deployed 2026-12-24): 0.72 s instead of
  3.59 s for the 38 sources of a run, on a copy with 795,970 sightings.
- **Two ways to skip the read are provably identical in result and not built:** when
  fewer fresh items come than the minimum, and when every field is present on some fresh
  item.
- **`has_body` would credit a title-only text with a body** when the posting has a
  location (`boundary.py:269-276`: the text is compared with title and location joined,
  so a text of the title alone differs from it). No adapter produces a title-only text.

### D29 — Capture and replay: cookies are not replayed, the R3 verdict is not stored, and an unexpected error writes its full message **open, found 2026-12-08**

- **Cookie state is not replayed.** A recorded `Set-Cookie` value is replaced at record
  time and the placeholder is not a well-formed cookie (`capture.py:26-40`). Harmless
  while no adapter reads a cookie; an adapter that does cannot be proven by replay until
  this changes.
- **A capture does not store the R3 verdict.** It stores the adapter's result and the
  refusal, if any (`capture.py:272-294`); R3 is computed again at replay from the
  recorded known keys. So a capture says nothing of what the runner decided at the time.
- **`run.poll`'s generic `except` writes the full exception message** into
  `source_poll.error` (`run.py:273-279`), which can carry a path. Pre-existing, not
  introduced by this work; the guard's own messages quote keys cut to 60 characters
  (`boundary.py:88`) for the same reason.

### D30 — The Sample route in the web interface calls `fetch` directly, so the guard does not cover it **open, found 2026-12-08**

`vedetta/web/app.py:354-387`: the route builds the adapter and calls
`adapter_cls().fetch(source)` (`app.py:381`), outside `run.poll`, so nothing from
`boundary.check` applies to what it shows: a key collapse reads as a longer list of
titles, and a keyless response reads as a short one. It already records nothing and
discards the adapter's notes (ADR-0019, consequences). It is a preview for a human who
reads the titles, which is its purpose, so this is a limit and not a fault; it is listed
because the guard's coverage is otherwise "every poll".

---

### D31 — Eightfold: what the first adapter leaves open **open, found 2026-12-08; the adapter deployed 2026-12-09**

Written from one set of read-only measurements of one board; run against it once since,
on a copy of the data (2026-12-09, changelog): two polls, both `ok`.

- **The run lock did not last a first reading: closed 2026-12-09, deployed
  2026-12-09.** The lock is now stale 30 minutes after its last refresh, not its start
  (`runlock.py:107-119`); every request a run sends refreshes it, at most once a
  minute (`run.py:204`, `base.py:327-328`, `runlock.py:221-227`),
  so no silent stretch can reach 30 minutes but one request hanging that long. The
  holder is known by a random token, not a pid; a new lock is linked into place whole,
  a refresh or a take-over replaces it whole, and a take-over is claimed by a marker
  named after the bytes judged stale and created exclusively, so of two contenders
  exactly one wins (`:166-190`). A holder that finds the lock no longer its own
  stops at its next request (`LockLost`, `:80`): the run is marked failed with
  the reason, its finished polls stay, no digest is composed for it, the command exits
  4 (`run.py:988-1009`). Release removes the lock only if it is still ours
  (`runlock.py:251-271`), read before it is moved aside, so a lock already taken
  over is never away for a moment in which a third run could start (`:256`). A
  holder silent past the stale window that finds the lock gone stops rather than put
  it back: a run that took it over may have finished meanwhile (`:236`). A take-over
  marker, and a temporary or moved-aside file, older than the stale window is swept
  before every acquire judges (`:193-209`, `:313`), by the file's own time: a
  contender that died after claiming its marker otherwise refused every later start
  for good. A FRESH marker of a dead claimant still costs up to 30 minutes of refused
  starts, then is cleared. `relabel` and `backfill-text` refresh the lock per posting
  (`run.py:889`, `backfill.py:80`) and, like `reread-text`, exit 4 and keep nothing
  if it is lost; `vedetta run` names the stopped run and `vedetta digest --run N`,
  which rebuilds it (`run.py:1008`). A lock of the version before is judged by its
  start, as it was. Tests: `tests/test_runlock.py`. What it was: `runlock.STALE_AFTER` was 30
  minutes counted from the lock's `started_at`, never refreshed. A
  first reading of the measured board took 80 minutes on the trial of 2026-12-09 (about
  2,390 requests 1.5 s apart),
  so a second run started after 30 minutes takes the lock over and the two interleave.
  Both poll every source - the Eightfold board read whole twice at once, since it has no
  sighting until the first reading returns - and the first run, ending, deletes the lock
  the second holds, so a third could start unlocked. A first reading started by hand 30
  to 80 minutes before the daily run, or a Run now more than 30 minutes into one the
  daily run began, does exactly this. The heartbeat is not at risk: progress is
  reported per listing page and per advert, and written at least every 20 calls
  (`progress.py:28-35`), well inside its 10 minutes.
- **The re-read command does not cover it.** `reread.PLATFORMS` is Workday and
  SmartRecruiters (`reread.py:146`): a posting whose detail failed keeps its listing
  text (title and places) for good. A rule that reads the advert's body never fires on
  it, so its labels rest on title and place alone. `_read_entry` already returns the
  detail's status, as Workday's does, so adding it is a listing join and a platform
  name.
- **A refused detail costs two requests.** The once-more after a bare 429 applies to
  every request, not only the first, because where a connection is reopened cannot be
  seen from here. On a board refusing every detail that is two requests and a 6 s wait
  per new posting, up to the budget, before the poll ends.
- **The pace is the one measured, not the one needed.** 1.5 s passed five times in a
  row; nothing faster was tried. The trial of 2026-12-09 answered whether it holds: a
  first reading of 267 listing requests and 2,120 details at that pace, 80 minutes,
  met one refusal, the expected first; the daily poll after it, 267 and 6, the same.
  **1.0 s by the operator's decision of 2026-12-17, deployed 2026-12-18:** two polls by day on a
  copy, one at each pace: at 1.0 s, 259 listing requests in 6 minutes and 150 details,
  589 s in all, every one of the 409 answers 200 and none a 429; at 1.5 s, 281 listing
  requests had taken 9 minutes. One trial at 1.0 s, by day; nothing faster was tried.
- **Two views, measured 2026-12-08: decided and built the same day.** Seven listing
  requests of one client, 3 s apart, read `count` N, N, N, N+4, N, N+4, N+4: the board
  serves two views of the same list, one with four more postings at the top. A rule
  that made a poll SHORT whenever `count` moved, built first, would have fired on every
  poll; it was removed. Built instead, by the operator's decision: an overlapping walk
  anchored on ids (`adding-an-adapter.md`, "If the platform is `eightfold`"), SHORT only
  when a page cannot be linked to what was read. What stays open: views eight or more
  apart can exhaust MAX_REQUESTS - at 2,080 postings, in the reviewer's simulation, 32
  random walks in 100 at k 8-12
  and 93 at k 13-20, all SHORT; the walk relies on one thing it cannot check: the views
  share their order (a posting re-dated to the top mid-walk can be missed). That they
  differ only at the top was assumed too, and the trial of 2026-12-09 showed it false:
  the "views" are the board's answers lagging minutes behind a change, wherever the
  change is - three postings taken down in the middle of the list were still served by
  15 of 266 answers. An `ok` poll still misses no open posting that was listed before the
  change, under any lag, which only keeps a taken-down posting a day or leaves a new one for the next poll
  (`adding-an-adapter.md`, "What a lag can cost an `ok` poll"). A third, that a posting on the richer view only is collected only when that
  view answers start 0, is mostly closed: the top is asked again, up to eight times, at the end
  of a walk that never read it on the fullest view, and a poll that still has not, with
  an open posting on record unseen, is SHORT - which happens on any day a posting on record
  was taken down, so on most days: in the reviewer's stand-in walks at k 4, with the
  richer view answering 30 of 100 requests, 24 polls in 100 with three re-asks and 3 to
  4 in 100 with eight (at half the requests, 6 and 0); with views more than a page
  apart, every such day. The count is how the fuller view is recognised, so k postings
  taken down during the walk make it look like the top already read, and its own
  postings then go unasked.
  A run of positions without an id no longer holds the walk (it made it run to the cap);
  a full page past every declared `count` is said. And k was measured twice: 4 added at
  the top (2026-12-08), 3 taken down mid-list early in a walk
  (2026-12-09). In the second poll of the trial every answer but one carried a `count`
  one higher than that one.
- **The top re-read can be spent on a stale answer: open, not built.** The rule fires
  when some answer carried a larger `count` than every answer read at start 0. With the
  board lagging after a removal, that larger `count` can come from a stale answer still
  holding the postings just taken down, not from a fuller current one. When the eight
  re-asks never meet a stale answer, the postings on record not seen are exactly the
  taken-down ones, and the poll is SHORT: that day's closures, the right ones included,
  wait for the next whole poll. In stand-in walks with stale answers only deep in the walk, 22 of
  the 23 that met one ended so; with the rhythm measured, none. How often the board does it is unmeasured:
  two polls, neither hit it.
- **Closed postings counted as unseen: fixed 2026-12-15, deployed 2026-12-18.** The top's check
  counted every key ever recorded, closed ones included, so after the first closures it
  could never find none, and over half its number was closed postings (measured in
  production run 96: 204 of 371 were closed; 167 were open); it now counts only keys with
  an open posting (`run.open_keys`, `Adapter.open_keys`). Open postings gone from the
  board are still counted, so this alone is not expected to end the daily SHORT. A SHORT
  poll closes nothing for that employer, so open postings gone from the board accumulate
  until the next whole poll (167 in run 96, above the 41 to 113 newly absent in any
  single day): the count is not a day's.
- **The board serves snapshots; a walk that meets a switch is read again: built
  2026-12-17, deployed 2026-12-18.** Measured 2026-12-16, the first listing page asked once a
  minute for two hours around the daily run: `count` and the first page changed only at
  multiples of ten minutes and held in between - a snapshot replaced every ten minutes -
  and no old and new answers were seen interleaved at that hour, against the hypothesis
  of 2026-12-15; the changes were clean switches (one went back by one). The daily poll
  lasts about 12 minutes (706 s and 725 s on 2026-12-16 and 2026-12-17), so it crosses a
  switch: on 2026-12-16 one took 13 postings down mid-poll, the top's check made it SHORT,
  and nothing was closed. Every poll since 2026-12-15 is SHORT, and the open postings on
  record grow (2,292 against about 2,080 on the board). Now a walk in which 16 answers in a
  row (`SWITCH_RUN`) carry a `count` no earlier answer of it carried is dropped, and the
  listing is read again from the top on the new snapshot, once (`_switched`, `_restart`
  in `eightfold.py`), and a note says the listing was read again. The walk read again
  keeps two things of the dropped walk. Its tops, the counts it read at start 0: without
  them the rhythm measured on 2026-12-09 - a stale copy in the first twelve answers,
  stale answers again later - ended SHORT where it had ended whole, and with them it ends
  whole again, at 294 listing requests instead of 267, collecting exactly the current
  list (`test_the_rhythm_of_2026_12_09_still_ends_whole`). And the open postings on
  record it read: they count as seen and come back re-sighted, never read as new, never
  closed by that poll, never counted against `count`. Two reviews on 2026-12-17 found
  that less was not safe. Without them, a posting on record taken down at the switch and
  put back while the walk was read again, where that walk did not read it again - its
  top not asked again because the count was among the tops, or its place already passed
  - was closed while on the board: taken off the top and put back with another count,
  from mid-list to the top, back at its own place
  (`test_a_posting_taken_down_and_put_back_is_not_closed`).
  Carrying only the first page read at each top, tried first, still closed a posting on
  the board in 74 of the 96 put-back stand-in polls below, and in 24 with views
  alternating. A posting taken down at the switch that the dropped walk had read is not
  closed by that poll: it stays open as long as some answer still holds it, as with the
  code before (the fourth review modelled six days: the same closing day as the code
  before). **Against the code before the restart (6e131e8) - accepted by the operator,
  2026-12-17, within these bounds.** With one switch per walk, and with switches ten
  minutes apart as measured, the fourth review's 11,448 stand-in cases found none worse
  than the code before. This change's own stand-in suite, 739 polls judged at the same
  moment - the board when the longer of the two polls is over - SHORT / `ok` missing a
  posting on the board, before and now: clean switches
  (81) 34 / 0 and 7 / 0, and one before that raised "listing stopped"; two switches
  (15) 15 / 0 and 12 / 0; the rhythm of 2026-12-09 (21) 0 / 0 and 0 / 0; stale runs
  (34) 31 / 0 and 16 / 0; views alternating 1 to 12 apart (480) 36 / 0 and 28 / 0;
  postings put back off the top with another count (48) 0 / 0 and 0 / 0, from mid-list
  to the top (12) 0 / 7 and 0 / 7, at their own place (36) 0 / 16 and 0 / 12; postings
  added at the top (12) 0 / 0 and 0 / 0. In this suite none is SHORT where the old was
  whole and none misses a posting the old collected; the misses left under both are
  postings put back at a place the walk had already passed while they were away. With
  several switches within one walk - not observed on the board - the restart moves the
  moment each place is read and cases go both ways: on 4,000 random cases with 1 to 4
  switches within 110 requests, 42 wrong closures and 44 SHORT polls where the code
  before was whole, against 54 wrong closures made only by the code before and 231 of
  its SHORT polls now whole and right. How it can be worse: a switch, then a posting
  taken down and put back beyond the point the dropped walk reached, which the old walk
  read while it was there; a second switch after the moment the old poll would have
  ended; a poll the old code ended SHORT for another reason, now `ok`, with the limits
  of any `ok` poll. At the real paces, 1.0 s against 1.5 s, a few cases differ with no
  restart at all, from the pace alone (9 in the fourth review). Carrying no counts at all
  would avoid the 7 from mid-list to the top but leave the rhythm of 2026-12-09 SHORT in
  18 of 21. A count
  seen before - copies answering in turn - or a shorter run - a stale page - does not
  restart it. Why 16: stale answers deep in a walk were measured one or two at a time
  (2026-12-09); that day's twelve stale answers in a row were the walk's first twelve,
  which cannot be a switch, nothing having come before them; and the stand-ins of the
  tests need at least 14 to keep their outcomes. 16 answers take about 22 s at 1.0 s. A
  second switch during the walk read again is met by the rules every walk has, the kept
  postings counted as seen - SHORT when an open posting on record that neither walk
  read is unseen and the top's check fires, as in the test of two switches; a switch in
  a walk's last 16 answers, or confirmed only by the re-asks of the top, is not
  restarted on. **When it helps:** the walk read again must end before the
  next switch, so 16 answers and a whole walk must fit in the ten minutes a snapshot
  lasts. Measured 2026-12-17: at 1.5 s, 281 listing requests in 9 min 0 s - with the 16
  answers (about 31 s) about 9.5 minutes, half a minute to spare; at 1.0 s, 259 in 6 min 0
  s - about 6.4 minutes, three and a half to spare. Worst case, a switch met at the end of
  a walk: about 520 listing requests at the measured size, some 9 minutes of pauses at
  1.0 s, within the 700 of `MAX_REQUESTS`, which counts both walks. Not yet observed on a
  real switch: whether it ends the daily SHORT is not measured.
- **The rate of change, for the record (2026-12-09):** 6 postings added and 5 taken
  down in about 90 minutes between the two polls of the trial; 3 taken down early in the
  first walk.
- **A detail that answers 200 is not a listed posting.** Of the 5 postings the second
  poll of the trial closed, each was gone from the listing as served - its two
  neighbours in the first poll's listing adjacent in a page of the second's - and asked
  directly, 4 answered 404 and 1 still answered 200: a posting taken off the listing
  whose page is still served. The listing, not the detail, says whether a posting is
  open on this platform. On the first reading 2 of 2,120 details answered 404 - postings
  probably gone between listing and detail - and were kept with their listing text.
- **The daily NOTE line: closed 2026-12-08.** The operator decided the expected first
  refusal is not reported when the re-ask is answered 200 (`Adapter._worth_saying`); the
  capture keeps both exchanges, and every other retry is still noted.
- **A repeated id that differs** (title, places or address) is said in a note and makes
  the poll SHORT, the first copy kept (`_said_clashes` in `eightfold.py`); nothing
  measured shows whether the board ever does it.
- **Undecided by the measurements**, and read conservatively: the location filter
  (unused, measured unreliable); `standardizedLocations` (unused, the one seen read
  "Multiple Locations"); the detail's own `location` and `publicUrl` (unused, so a
  posting reads the same with or without its detail); `department` (kept in `raw`
  only); whether `count` is the same on every page (checked on every page); whether an
  `id` can be anything but an integer (a non-empty string is taken as it is; every one
  of the 2,120 the first reading saw was a 16-digit integer).

---

### D32 — `/health`: a first check that hangs blocks every probe, and a replaced file keeps the old ok **found 2026-12-10; the first point open, not built; the second closed 2026-12-10, deployed 2026-12-10**

Found in review of the reused integrity check (`vedetta/web/health.py`, changelog
2026-12-10).

- **A first check that hangs blocks every probe without limit.** With no result yet -
  the first request after the interface starts - a probe that arrives while the check
  runs waits for it, with no bound. The server has four threads
  (`vedetta/web/__main__.py`), so a first check that never finishes takes the whole
  interface with it. The code before had the same exposure: every request ran the check
  and waited. An option: a bounded wait that answers not ok, with a reason, when the
  first check has not finished. The same wait, and the same exposure, when the file at
  the path is replaced while a background refresh of the old one runs: the probe waits
  for that refresh to end, then checks the new file (shown on a test database with the
  change of identity injected: a 4 s refresh in progress, a 3.9 s wait).
- **A database file replaced by another keeps the old ok for up to `REUSE_FOR`.** The
  result is kept per path, so a file swapped for a different database - a restore, say -
  is reported with the old file's integrity for up to 15 minutes; an emptied or deleted
  file is still caught on every request. Keying the result on the file's identity (its
  inode and device) would refresh it at once. **Closed 2026-12-10, deployed
  2026-12-10:** the reused result now carries the identity of the file it was taken from,
  and a different file at the same path is checked at once, the probe waiting for it
  (changelog 2026-12-10, "`/health` opens nothing on the database file"). A file
  overwritten in place keeps its identity and is caught by the next check.

### D33 — An API and a command line complete enough for agents to operate everything **designed on 2026-12-10; the read contract and the first read verbs of Phase 1 built in the repository on 2026-12-15, deployed in the image 2026-12-20, not installed**

The operator's request of 2026-12-10: for a future implementation, a council could design
a system of API and command line through which agents can control everything, should that
be wanted. A council designed it the same day: two plans, an attack on each, an
arbitration (verdict: fix one plan with fifteen decisions), the operator's answers to what
was left open, and a final plan that passed review. On 2026-12-15, at the
operator's go, the first part of Phase 1 was built in the repository: ADR-0021 and
`docs/agent-interface.md` (the read contract), `vedetta/api/core.py`, the digest-state
extraction, the fourteen read verbs in `vedetta/api/reads.py`, and the command `vedetta api
v1`. The host gate, the measurements (one on a coherent copy before the installation, one of
latency through the installed gate), the installation and the parity check are not done;
nothing is installed on the host - the read verbs are in the image deployed on 2026-12-20,
where no agent can call them - and entry criterion E1 is still not confirmed.

- **Where it starts from.** The command line has ten commands (`init`, `run`, `relabel`,
  `outbox`, `digest`, `dedupe`, `backfill-text`, `reread-text`, `replay`, `check`) and prints text
  for a person. The interface serves pages and one machine-readable answer, `/health`.
  Neither says, in a form a program can rely on, how a run went source by source, which
  sources are failing and since when, or what a change to the watchlist would do before
  it is made.
- **What that cost in practice.** Operating the deploys and the first runs of 2026-12-09
  and 2026-12-10 took a new throwaway script for each question: the outcomes of a run,
  the state of the new sources, an edit of the watchlist through `configstore.patch`,
  the timing of `/health`. Each read the database read-only or called internal functions;
  none is a contract.
- **Why a council and not a patch.** A wrong design here is expensive: it is a control
  surface over data that is private and over actions that cannot be taken back. It also
  meets a row of "Deliberately not doing" below, authentication on the interface.
- **A fact the arbiter verified in the code, which holds at commit `db3d615`.** The
  interface has no
  authentication, and its actions work for whoever reaches it: nothing is checked before
  a run is started (`vedetta/web/app.py:520-553`), a relabel (`app.py:615-631`) or a
  configuration save (`app.py:438-497`). That is why the "Deliberately not doing" row on
  authentication holds only while the private network is the only way in, and why the
  design below does not put the agents' surface in the interface. The row still says what
  is true and is unchanged.
- **What the operator decided.** From the brief: the perimeter is the application and its
  operations (reads; configuration, runs, trials on a copy, digests, maintenance; deploy,
  rollback, snapshots, copies of the data, publication of a branch), and the boundary is
  free reads, anything tried on a copy, and a person's confirmation, enforced by the
  design and not merely asked for, for whatever changes production or leaves the
  installation. Then nine answers to what the arbiter left open:
  1. agents will run in an environment of their own, with their own identity on the
     private network, able to reach only the host's SSH port;
  2. the host's Python meets the gate's requirement; which account is "the person" is
     fixed when the phase of real actions is built;
  3. a person confirms in a terminal on the host;
  4. confirming a real run also covers queueing its digest;
  5. **networked trials on a copy are free for any address, within caps, with no
     exclusion of private addresses.** This is the operator's decision, against the
     arbiter's, which would have kept them free only for sources production already
     polls. Its price, as the arbiter stated it: an agent can make the host fetch
     addresses it chose, the home network included, and a free trial bypasses the rule
     that enrolling a source is a human act. What bounds it is the caps and the record of
     every call;
  6. deleting an agent's own copy needs a confirmation;
  7. the numbers the code does not hold - proposal lifetime, the scheduled start and the
     window before it, caps on copies and trials, the minimum interval between reads - are
     parameters of the installation, outside the repository, fixed by the operator at each
     phase;
  8. the installation's own operation scripts can be changed to take a plan mode, a result
     file and a stage file; the deploy script already detects a run by container name and
     by the run lock; a branch reaches the server as a bundle and is pushed from there;
  9. no read-only SQL verb.
- **The form chosen, and the one rejected.** Chosen: a versioned JSON command group,
  `vedetta api v1 <verb>`, running inside the application's image, reached only through a
  gate on the host that runs as the forced command of an SSH key, one key per agent, so a
  caller's name comes from the host's own file; agents read and try freely, and only
  propose real actions, as a frozen and hashed command that runs only when a person
  confirms it on the host; every call goes to a chained, root-owned record. Rejected:
  routes in the web interface, because the interface has no authentication and its
  actions already work for anyone who reaches it; because it has no path to the host for
  operations; and because a deploy recreates it, so the contract would vanish in the middle
  of the deploy it reports on.
- **Four phases.** (1) The read contract: every question the throwaway scripts answered,
  as a verb with a stable answer. (2) Copies and trials: a copy is a container in which
  production is not mounted, and a networked trial holds production's run lock. (3)
  Confirmation and real actions on the application. (4) Operations: snapshot, image,
  deploy, rollback, publication, through the installation's own scripts.
- **Entry criteria, in order.** First (E1), that an SSH key with a forced command and a
  per-account sudo rule survive an upgrade of the host's operating system. Read on the
  host on 2026-12-10, read-only, and against the host system's documentation; provisional
  until an actual upgrade is observed:
  - the account's SSH keys and its sudo rules are fields of the host's own account
    configuration, and the keys file on disk matched those fields exactly (measured).
    Both the home directory and the system configuration directory live in the part of
    the system an upgrade replaces (measured), so what survives is what the host's
    configuration regenerates, not what is written by hand (inferred from the two
    measurements);
  - a per-account sudo rule limited to named commands is a supported setting of that
    account configuration (documented), so it is expected to survive; a hand-written sudo
    file is not (documented, and in users' reports);
  - whether a forced-command option on a key is accepted by that configuration and kept
    is **not established**: no key on the host carried options on 2026-12-10 (measured),
    and the
    documentation does not say. It needs a trial on the host by the person, then an
    observed upgrade.

  Until then E1 is open, and the arbiter's condition stands: if it fails, the form has to
  be planned again. Then the agents' separate environment, checked from the
  agent's side, before any phase that enforces anything. Then the parameters each phase
  needs, fixed by the operator. Then the account that counts as the person, fixed before
  the first real-action verb.
- **Still open.** Ten points, each to be decided at the step that depends on it: how the
  first entry criterion is verified; whether taking a snapshot needs a confirmation; six
  behaviours of the gate (whether a read that meets another waits or is refused, what a
  broken record chain does, where two limits are set, what happens with no deploy stage
  file, which container options real actions get, a lock-holder killed near the scheduled
  start); how the in-image configuration save learns that its target is production; and
  which file holds the watchlist preview flags.
- **Where the plan is.** The final plan is working material and is kept outside the
  repository. Its first step is what writes the public contract: an ADR and a document
  of the interface.

---

### D34 — An open of the database can still stall for about 5 s **open, found 2026-12-10, not built**

Measured on 2026-12-10 (changelog of that date, "`/health` opens nothing on the
database file"): on production's file system, the first query of a fresh connection to
the database stalls for up to about 5 s, a few times in a hundred opens; a plain file
truncated after being written through a mapping stalls the same way, without SQLite. An
inference, not measured: the first connection truncates the `-shm` file, and the
truncate waits for the file system's periodic flush, 5 s by default.

`/health` no longer opens the database on the request path, but these still can meet
the stall: the integrity check itself, every 15 minutes in the background; the first
request after the interface starts, which waits for it; `vedetta check`; every probe
while the last check failed, since a failure is never reused; and a page whose
read-write open follows that 15-minutely read-only one. Before, every probe could.

Options not taken:
- **A read-only connection held open for the interface's life.** Measured: with one
  held, no open stalled (0 of 233). Its price, measured too: a writer that closes while
  it is held leaves its WAL in place, not checkpointed, and closing the held connection
  does not clear it either; it also keeps a descriptor on a file that may be replaced.
- **Moving the database's read-only openers to one long-lived connection**, so that
  each page does not open its own: the same price, and a change to every reader.

Neither was taken while the remaining stalls are off the probe's path, but for the first
request after a start; revisit if a page or a run is seen to wait on one.

### D35 — The read-only integrity checks built their SQLite URI from the raw path **found 2026-12-15, fixed 2026-12-18, deployed 2026-12-18**

`db.check` and the `/health` check opened `f"file:{path}?mode=ro"`: a `?` or `#` in the
path ended it early, so they opened another file read-write and created it (measured
2026-12-15), and `%` sequences were decoded. Latent: the production path has none of
these characters. Both now use `db.ro_uri`, which makes the path absolute without
normalising `..` (`Path.absolute()`: folding `link/..` by its text, as `os.path.abspath`
does, read another file where `link` is a symbolic link - found in review on 2026-12-18
before the fix was kept) and percent-encodes it into a `file:` URI with `mode=ro`. A
known limit, not measured: a Windows UNC path becomes `file://server/...`, which SQLite
accepts only if built with `SQLITE_ALLOW_URI_AUTHORITY`.

### D36 — Every page of the web interface created the database **found 2026-12-01, fixed 2026-12-18, deployed 2026-12-18**

Every route opened its connection through `db.connect`, which makes the directory,
creates the file, migrates and runs the schema; the running banner did the same on every
rendered template. With no database - a volume not mounted - `/health` answered "missing
or empty", and the first page anybody opened to see why created an empty database, after
which `/health` checked that one. A triage made in that state would have been written
into the new empty file instead of the real one.

Now `open_db` (`web/app.py:142`) never creates the database. With none, a reading route
gets an empty database in memory - the schema and no rows - and the page renders empty
with a notice; a route that changes something passes `writing=True` and gets no
connection: it is refused before any write, and the reader is told their change was not
saved. The writers are triage and relabel; Sample and the configuration Check write
nothing and stay readers. The banner (`web/app.py:198`) asks an empty database in memory
when there is none. `POST /run` (`web/app.py:520`) still creates the database on
purpose, as a run initialises a new installation. Tests: `tests/test_web_no_database.py`.

Still open: a route added later that writes and does not pass `writing=True` is served
the empty database in memory, and its write is lost; the rule is in `open_db`'s
docstring. Between the existence check and the connection the file could disappear and
be created again; that window is the time between two calls, and was not measured.

### D37 — While the review is on, its worker holds one connection to the database for as long as it runs **open, recorded 2026-12-21, not built**

The worker thread of the optional AI review (`loop` in `vedetta/review/worker.py`) opens
one read-write connection on the first cycle that finds the database file and keeps it
until it stops. That is the shape D34 declined for `/health`: there, with a read-only
connection held, a writer that closed left its WAL in place, not checkpointed
(measured). The same is expected of this connection; it was not measured for it. With
the review off there is no thread and no connection (ADR-0018, A7), so an installation
that never switches the review on pays nothing. An option: one connection per cycle,
at the price of an open every five seconds, each of which could meet D34's stall
(inferred, not measured).

### D38 — The review's held connection survives a replaced database file **open, recorded 2026-12-21, not built**

The connection of D37 is opened once, by path, and nothing checks afterwards that the
file at that path is still the one it opened: the worker has nothing like the identity
check `/health` gained in D32. A database file replaced by another while the interface
runs - a restore that renames a copy into place, say - leaves the worker reading the old
file's postings and writing its reviews into a file nothing else reads, until it stops
or the interface is restarted. Not measured; at best that, and at worst a corrupted new
file, since the WAL and shared-memory files are found by name and SQLite lists renaming
a database in use among the ways to corrupt one. Options: compare the file's identity (inode and device)
on every cycle and reconnect when it changes, as `/health` does; or state that a restore
of the database takes a restart of the interface.

### D39 — What the review can spend, and who may spend it **open; decided when the review is first switched on**

The daily cap, `limits.daily`, bounds the automatic path only: the attempts the
worker starts on its own that reached a model on that UTC day (ADR-0018, A7). Outside
it: "Queue 25 older" on the review page, 25 postings per press;
`vedetta ai-review --queue N --apply`, N per run; `--retry ID --apply`, as Try again;
"Try again", at most one
attempt per press (A8); `vedetta ai-review --drain --limit N`, bounded by its N; and
`vedetta ai-review --probe`, one request each time it is run, which writes no row and so
shows in no count. What bounds the spend is the number of open workable postings with no
`ok` review of their current text, plus the retries each may take before it is retired
(A2), plus one attempt per press of "Try again", plus one request per probe, plus, while D42
is open, a second call for a posting queued twice at once. For a
hosted provider that is money; for a model on the reader's own network, the machine's
time.

The interface has no login, so whoever can reach the review page can press Queue,
once for every 25 postings left, and Try again. Whether that is acceptable, and what
access the page needs if it is not, is decided when the review is first switched on;
until then it is open, and switching the review on exposes that spend to whoever can
reach the interface. D43 widens "whoever can reach it".

### D40 — A finished attempt can still be removed through a connection without the review's authorizer **open, recorded 2026-12-21, not built**

The review's own connection refuses an UPDATE of an `ai_review` row's id under any of
its names (`vedetta/review/store.py`, `_authorizer`), and the two triggers in
`db.SCHEMA` refuse rewriting a finished row and replacing one by INSERT. Neither covers
an UPDATE of an **open** row's id through a connection opened by `db.connect` alone,
which carries no authorizer. Measured on 2026-12-21, on a fresh database with SQLite
3.55.0: `UPDATE OR REPLACE ai_review SET rowid = 1 WHERE id = 2`, row 1 finished `ok`
and row 2 `requested`, was accepted; SQLite deleted row 1 to resolve the conflict, and
row 2 took its id. The finished attempt is gone, with no error. Nothing in the program
writes `ai_review` except through `store.py`, so it takes hand-written SQL or a future
bug in another module. Closing it needs a schema trigger: a BEFORE UPDATE on `ai_review`
that refuses a new id different from the old one. Not built, and whether it fires before
SQLite resolves the conflict is not measured.

### D41 — A `--drain` can have its attempt in flight closed by the interface's worker **open, recorded 2026-12-21, not built**

On every cycle the worker closes, as `interrupted`, any `running` row older than its
lease, `2 × provider.timeout_seconds + 60` seconds, reading `timeout_seconds` from
`review.yaml` that cycle (`_recover` and `_lease_seconds` in
`vedetta/review/worker.py`). A foreground `vedetta ai-review --drain` reads the file
once, when it starts. If `timeout_seconds` is lowered while a drain runs, a call the drain
still has in flight can be older than the worker's bound and be closed under it: the
drain's own `finish` is then refused by the trigger `ai_review_never_rewritten`, the
model's answer is lost after it was paid for, and the posting is charged a failure. Read from the code; not measured. It
needs both an edited timeout and a call that outlasts the worker's shorter bound. An
option, not tried: judge a row by the lease its holder took rather than by this
worker's reading of the file.

### D42 — Two "Queue 25 older" at once can queue a posting twice **open, recorded 2026-12-21, not built**

`worker.queue` reads its candidates, then writes one `requested` row per posting, each
committed on its own, with nothing holding the read and the writes together. Two presses
at the same moment - two tabs, or a press and `vedetta ai-review --queue N --apply` - can
read the same candidates before either writes, and queue each of those postings twice.
Nothing in `drain` skips a posting reviewed since its row was queued, so as the code
reads, the second row is a second model call on the same words (not measured). "Try
again" does not have this: `store.retry` checks and writes in one transaction. The same
shape would close this one.

### D43 — No POST route of the interface carries a token against cross-site requests **open, recorded 2026-12-21, not built**

None of the interface's POST routes (`vedetta/web/app.py`, `vedetta/web/review_page.py`)
carries a token or checks where the request came from, so a page on another site, opened
in a browser that can reach the interface, can submit a form to any of them. That was
already true of triage, Run, relabel, the saved views and the configuration editors. For
the optional AI review it is spending, which D39 leaves to whoever can reach the
interface and this extends to whoever can make that browser send a form: each forged
"Try again" costs at most one attempt, each forged "Queue 25 older" queues up to 25
postings. A forged save of `/config/review` can also point `provider.url` at another
host: with no key configured the adverts and the brief are sent there; with a key the
pin refuses every request (`vedetta/review/providers.py`). Options: a token in every form, or refusing a POST whose `Origin` names
another site.

### D44 — The worker's record of the attempts it opened is shared by the whole process **open, latent, recorded 2026-12-21, not built**

`_OPENED` in `vedetta/review/worker.py` holds the ids of the attempts this process opened
and has not finished, and every cycle's `_close_tracked` closes any still open as
`interrupted`. It is one set for the process, not one per thread. Today only the
worker's thread works attempts inside the interface's process - the page's buttons write
rows and send nothing, and `--drain` and `--retry` run in a process of their own - so
nothing meets it. If a second thread of that process ever worked an attempt, the
worker's next cycle would close it under that thread, as D41 describes for another
process. Keying the record by the thread that opened each attempt would close it.

### D45 — A rebuilt run that seeded one new source beside established ones calls its back catalogue new **recorded 2026-12-22, built 2026-12-22, deployed 2026-12-23; the last paragraph open**

`run.seeding` is 1 only when every source was seeding when the run started
(`run._execute_in`). A run that polls the employers already watched plus one just added
stores 0, although the new source's postings were recorded as seeded and the live digest
kept them out. The stored flag is all a later reading has: if that run's digest was never
sent (`vedetta run --stdout`), `vedetta digest --list` calls it NEVER REPORTED and counts
the seeded postings among those first seen, and `vedetta digest --run N` rebuilds them
under NEW AND WORKABLE, so it mails the back catalogue the run kept out. Reproduced on a
scratch database on 2026-12-22. It predates the change of the same day that decides
whether to send after the polls; that change did not widen it. The full answer is to
decide per posting, not per run, whether its source had a sighting before run N: in
`report_for` (`vedetta/digest/rebuild.py`) and in `status.finished_runs`.

Two neighbouring limits. A run on which every source was seeding when it started, and
whose digest went out because a poll failed, is stored with `run.seeding` 1 too.
If that digest is lost, `vedetta digest --run N` rebuilds it as a seeding run and the
dispatch skips it ("nothing sent, by design"), failures and all; on a first installation
that is also where the hint printed after a lost lock leads, since it names the same
command. The rebuild did the same before the change of the same day, and each later run
whose poll fails is still mailed live. Deciding in `report_for` as the run does, from what
each poll of run N recorded, would close it.

And `vedetta run --seed` on established sources, when a source fails, now sends a digest
whose SEEDED line says the postings it first saw came "from N newly watched source(s)"
(`vedetta/digest/render.py`), although the sources are not new. Before that change such a
run sent nothing, and the line was only printed on the terminal. Both reproduced on a
scratch database on 2026-12-22.

Built 2026-12-22, deployed 2026-12-23: the first two paragraphs are closed, the third is
not.
`report_for` now decides per source, as the run did. A source was seeding on run N
when it has no sighting from a run before N, or when `run.seeding` is 1, which also
covers `--seed`; a posting first seen on run N is seeded when the source of its
earliest sighting on that run, the one whose poll created it, was seeding. Each poll's
`seeding` follows its own source, and the rebuilt run is a seeding run only when every
source polled was seeding and recorded a posting on it, as `run._execute_in` decides
after the polls; so the run of the second paragraph is rebuilt to be mailed, failures
and all. `status.finished_runs` adds `seeded`, counted by the same rule, and a run is
NEVER REPORTED only when it first saw a posting that was not seeded; `first_seen` and
`workable` still count every posting the run saw first, as the API's `runs` documents,
and that verb classifies with the same count. Seeding is still decided per source,
once, not per posting: a probe on the `sighting_key` index for each source of the run,
and one read of the run's own sightings when one of them was seeding. No schema change,
nothing a live run stores or sends changed. Tests: `tests/test_rebuild_seeding.py`,
mutants in `tests/mutations/rebuild_seeding.toml`.

Two things this does not change. The total under `vedetta digest --list`, "N workable
in total", still adds up the `workable` of every posting a NEVER REPORTED run first saw,
seeded ones included. And a run of the second paragraph whose digest was lost is still
listed "seeded, by design", as a run on which every source was seeding, although its
rebuild is now sent. The live rule the rebuild follows depends on polling order, and can
keep a new posting out of the digest: D46.

### D46 — A new posting first listed by an employer's new source, beside its established one, is filed as seeded **open, latent, recorded 2026-12-22, roads measured 2026-12-23, not built**

Seeding is decided per source, once, when the run starts (`vedetta/run.py:596`): a source
with no sighting yet (`run.py:552`) is seeding for the whole run. A posting is then filed
by the source whose poll created it. `reconcile` (`run.py:655`) answers `is_new` only to
the poll that inserts the posting (`run.py:420`), only that poll files it
(`run.py:661`), and it files it as seeded when its own source is seeding
(`run.py:680`). When one employer has an established source and a newly added one, and
both list for the first time on the same run a posting that is genuinely new, the source
polled first creates it. If that is the new source, the posting is filed as seeded and
kept out of the digest. The established source's poll comes later, finds the posting by
its identical title and location (rule 2, `run.py:376-386`), records its sighting
(`run.py:423`) and files it nowhere, although polled alone it would have reported it as
new. On the next run each source finds its own key and nothing is new, so the posting is
never reported. Sources are polled by employer display name, then by platform name
(`run.py:64`): a new source whose platform sorts before the established one's hides the
posting, one that sorts after does not. Between two sources on the same platform the
query leaves the order undefined, so either can happen.

This is the failure the project exists to prevent: a new posting nobody is told about.
The digest gives no sign of it. Its subject reads "nothing new, 1 seeded", and the
posting is only counted on the SEEDED line, among "existing postings from 1 newly watched
source(s): Example Corp" (`vedetta/digest/render.py:91`), which also says they are
history, not news. A new source that lists its back catalogue as well hides the new
posting in that count. When the two sources give the posting different locations, rule 3
keeps two postings and the established source's copy is reported as new: the limit needs
the same normalised title and location from both.

Not reachable in production as it stands. Measured read-only on a copy of the production
database of 2026-12-15, run 96: 38 sources are polled, one per employer, and no employer
has two polled sources; one employer has two registered sources, one of them polled. It
becomes reachable the day a second source is added to an employer already watched: an
employer moving to another platform, or a second route to the same postings.

Reproduced on a scratch database on 2026-12-22: one employer with an established source
and a new one, both listing the same new posting on one run, in both polling orders. With
the new source first the posting was seeded, the subject read "nothing new, 1 seeded" and
the title was nowhere in the body; with the established source first it was under NEW AND
WORKABLE. With the new source also listing two older postings, the first order gave
"nothing new, 3 seeded" and the second "1 new, 2 seeded", the new posting under NEW AND
WORKABLE. A rebuilt run (`vedetta digest --run N`) agreed with the live one each time.

Three roads, none chosen:

- (a) A posting created by a seeding source moves to `new` when a source that is not
  seeding sights it on the same run. The rule stays per source and the polling order
  stops mattering. The price: a posting is no longer filed once, when it is created; the
  loop must find it under `seeded` and move it, and its entry keeps the platform of the
  source that created it.
- (b) Poll established sources before new ones. One change to the order, and the rebuild's
  rule below still holds as it is. The price: the result rests on the order, so any later
  change to how sources are polled reopens this without a sign, and the order in which
  the progress page names the sources changes. So does the order of the digest's SOURCE
  HEALTH lines, which follow the polls (`vedetta/digest/render.py:175-187`), while a
  rebuilt digest orders its polls by employer name only (`rebuild.py:161`): the two
  would list the same sources differently.
- (c) Decide each posting's bucket at the end of the run, from all of the run's sightings
  of it: new when any source that sighted it was not seeding. Independent of the order
  and of the loop's shape. The price: the report is built inside the polls loop today, so
  this moves the filing of every posting first seen on the run to after the polls.

The rebuild mirrors the live rule: `seeded_postings` (`vedetta/digest/rebuild.py:87`)
files a posting by the source of its earliest sighting on the run, the one whose poll
created it (`rebuild.py:101`), and `status.seeded_count` counts with it
(`vedetta/digest/status.py:36`). Whichever road is taken, the rebuild must follow, or
`vedetta digest --run N` and `vedetta digest --list` would disagree with what the run
sent. `tests/test_rebuild_seeding.py` pins today's rule in both orders; under any of
the three roads its `early` case would expect `new`.

Measured 2026-12-23: each road built on a scratch copy and run against these cases, with
invented employers and fake boards. All three close the same cases, in both polling
orders and between two sources on one platform: the posting above; the same with the new
source also listing older postings; two established sources and one new, or one and two;
an established source that answers partially but lists the posting; titles that differ
only in what normalisation removes, such as a "(m/f/d)" suffix. An old posting that the
established source lists for the first time on the day the new one is added, and that is
in the new one's back catalogue, is then reported, as the established source alone would
report it. With different locations rule 3 still keeps two postings, as today. Over the
96 runs of the copy of 2026-12-15 none of the three changes what any run filed: no
employer there had two sources on one run.

- (a) 40 lines added and 16 removed in `vedetta/run.py` and `vedetta/digest/rebuild.py`,
  and no SQL statement more. The posting's entry in the digest keeps more than the
  creating source's platform: its URL, labels and workability too. With texts that
  differed, the posting went under EXCLUDED with the new source's URL when the new source
  was polled first, and under NEW AND WORKABLE with the established source's URL when the
  established one was. The order stops mattering on one run, given the same earlier runs:
  with the order of every run changed, 13 of 200 random sequences of runs reported
  different postings, through rule 3's `dup_of`, which does the same today.
- (b) 12 lines added and 1 removed, 3 of them executable: a sort of the run's sources in
  `run.py`, and the same order for the rebuilt polls in `rebuild.py`. The text above
  presents the disagreement in the order of SOURCE HEALTH between a live and a rebuilt
  digest as the price of (b): it exists today. On a scratch database an employer with two
  sources had its two lines in one order in the live digest and in the other in the
  rebuilt one, on each run of these cases; with (b) they agree for runs made after the
  change, and a run made before it is rebuilt with the same buckets in a different order.
  What the text above leaves out: the contested posting is then always judged on the
  established source's text, and its URL, publication date, labels and workability come
  from that source too. And a price measured: an established source with more new postings
  than its detail budget of 150 per poll (`run.py:209`), on the run the new source is
  added, defers the rest, and the new source creates them, seeded. With 160 new postings
  listed by both, 150 were reported and 10 never were. The established source's poll was
  SHORT, with a note that a later poll reads them, false for those 10: on the next run
  rule 2 finds the new source's posting and files it nowhere. (a) and (c) gave the same
  150 and 10; today it is 0 of the 160 with the new source first. The guarantee rests on
  the sort: polls run in parallel, or a second pass for retries, would reopen the case
  without a sign.
- (c) 32 lines added and 18 removed in the same two files. The text above says this moves
  the filing of every posting first seen on the run to after the polls; what moves is an
  append to the report in memory, and no write. On 8,000 postings the run took 14.9 s and
  14.3 MB at peak, against 15.3 s and 14.0 MB today. After a crash once the polls are
  done, with the new source polled first, `vedetta digest --run N` says new where today it
  says seeded. The posting's entry in the digest is still built from the creating source's
  text, as in (a), read in the code and not run.

For (a) and (c), a run made before the change that met this case is rebuilt differently
from what it recorded: on a scratch database, a run whose digest read "nothing new, 1
seeded" was listed NEVER REPORTED by `vedetta digest --list` and rebuilt as "1 new". None
in production: on the copy no run changes.

None of the three closes the same hole across runs. Each looks at one run, and the
posting is filed once, on the new source's first poll. In each of these cases, run on a
scratch database with today's code and with each road, the posting was seeded on that
run and never reported on a later one:

- the established source fails on that run and lists the posting on the next: the
  subject says "1 source failing" and SOURCE HEALTH names the source FAILED; nothing
  points to the posting;
- it answers partially, without the posting: SHORT under SOURCE HEALTH, nothing in the
  subject;
- it defers the posting beyond its budget: SHORT, with the note above that a later poll
  reads it;
- it serves the posting without a title: its poll stays ok, with a NOTE that a posting
  was served with no title, and on the next run rule 2 matches the titled posting;
- it lists the posting one run or more later: no sign at all.

In each the digest counts the posting on the SEEDED line, as history. The one platform
change on record, in sequence, falls in the same hole: D49.

### D47 — Rebuilding a recent run's digest scans `sighting` once for every posting it first saw **recorded 2026-12-23, road (a) built 2026-12-23, deployed 2026-12-24**

`report_for` (`vedetta/digest/rebuild.py:107`) finds the platform of each posting the
run first saw with one query per posting (`rebuild.py:126-133`), `WHERE g.posting_id = ?
LIMIT 1` on `sighting`. Nothing indexes `sighting.posting_id` (`vedetta/db.py:179-188`),
so `EXPLAIN QUERY PLAN` reads `SCAN g`: each lookup reads the table from its first row
until it meets the posting's earliest sighting. A posting first seen on an early run is
met at once, one first seen on a recent run near the end. The cost is the number of
postings times how far into the table their first sightings lie, and it grows with the
table, since every run appends its sightings.

Measured on 2026-12-23, on a workstation and on a copy of the production database of
2026-12-15 (96 runs, 795,970 sightings), the rebuild alone, median of three:

| run | postings first seen | mean depth of their first sightings in the table | rebuild |
|---|---|---|---|
| 4 | 4,275 | 0.4% | 1.2 s |
| 12 | 4,164 | 6% | 10.0 s |
| 91 | 2,613 | 93% | 113 s |
| 15 | 1,176 | 8% | 2.9 s |
| 96 | 354 | 99% | 14.0 s |
| 31 | 291 | 27% | 2.9 s |
| 80 | 2 | 81% | 0.08 s |
| 7 | 1 | 2% | 0.01 s |

About 30 to 60 ns per sighting row read, so about 40 ms per posting for the latest run.
The lookups are nearly all of it: on run 91 they were 2,613 of the 7,922 statements
executed and 118 s on their own, and with them answered by an index the same rebuild
took 0.13 s.

Who pays it: `vedetta digest --run N`, with or without `--stdout` (`vedetta/cli.py:197`),
and the API's `digest-preview` (`vedetta/api/reads.py:566`), 19 s for run 96. Both are
asked for by hand. The daily run never rebuilds: its digest is assembled during the
polls. `vedetta digest --list` (`cli.py:170`) and the API's `runs` count seeded postings
through `seeded_postings` (`vedetta/digest/status.py:36`), one query on the run's own
sightings, and do not pay it: `--list` took 2.1 s over all 96 runs, with or without the
index. On the production host, measured read-only on 2026-12-23 over 104 runs, it
took about a minute, and almost none of it here: the time is in two other counts, D48.
The interface never calls `report_for`.

Not a correctness problem: the lookup returns the same row however long it takes,
`report_for` only reads, and the command takes no run lock. A rebuild is the recovery
path for a digest that went missing, run rarely and late, and two minutes there is a
wait, not a loss.

The same missing index costs elsewhere, as the code already records. The daily run
reads each polled source's history with a query that scans `sighting`
(`vedetta/boundary.py:371-373`, called from `vedetta/run.py:239-241`): 4.4 s for its 40
sources on the same copy. The API's `posting` lists a posting's sightings by
`posting_id` (`api/reads.py:436-439`): 0.19 s per call. `vedetta/facets.py:104-108`
gives the same absence as the reason a list does not join `sighting`.

Three roads, none chosen:

- (a) An index on `sighting(posting_id)`: one `CREATE INDEX IF NOT EXISTS` in `SCHEMA`,
  which `connect` runs on every open (`db.py:410`), so the first open of an existing
  database builds it. It needs no entry in `MIGRATIONS`, which is for new columns
  (`db.py:262-263`). On the scratch copy: built in 0.53 s, the file 8.7 MB larger
  (1.9%), and one run's sightings (10,546, inserted one at a time, one commit) took
  0.203 s instead of 0.147 s. It bought run 91's rebuild in 0.13 s instead of 113 s, the
  history queries in 1.0 s instead of 4.4 s, and `posting` in 0.001 s. The
  price: a schema change, which `boundary.py:372` records as not allowed when that
  query was written; the build runs in whichever process opens the database first
  after a deploy, holding the write lock meanwhile, and its time on the production host
  is not measured. The lookup has no `ORDER BY`: with the index its query plan changed
  and it still returned the platform of the lowest-id sighting for all 12,585 postings
  of the seven runs checked, and `ORDER BY g.id` would make that explicit.
- (b) One query per run: the platform of each posting's earliest sighting on the run,
  read like `seeded_postings` (`rebuild.py:100-104`) through the `run_id` key. No
  schema change. On the scratch copy it took 0.024 s for run 91, where the lookups took
  118 s, and gave the same platform as today for all 12,585 postings checked; on that
  copy every posting's earliest sighting is on the run that first saw it, 0 of 23,787
  otherwise, and no posting had sightings from two sources; where one has, both queries
  take the lowest sighting id too: today's lookup the first its scan meets, in id order,
  this one through `MIN(g.id)`. The price: a posting with no sighting on its first run
  would read `unknown` where today's lookup finds a later one; none on that copy.
  Without the restriction to the run it scans the table once, 0.66 s. Only the rebuild
  gets faster: the history queries and `posting` keep their scans.
- (c) Leave it. Only commands asked for by hand pay, they finish correctly, and the
  slowest run of that copy took two minutes. It grows with the table. Ranked low.

Built 2026-12-23, deployed 2026-12-24: road (a). `SCHEMA` creates `sighting_posting` on
`sighting(posting_id)`, beside the table (`vedetta/db.py:189-193`), and `connect` builds
it on the first open of a database that lacks it; `MIGRATIONS` is untouched. The lookup in
`report_for` now reads `ORDER BY g.id` (`rebuild.py:128-133`): the platform of the
posting's lowest-id sighting, as before, stated in the query instead of left to the order
of a scan. On the copy `EXPLAIN QUERY PLAN` reads `SEARCH g USING INDEX sighting_posting
(posting_id=?)` and no temporary B-tree, so the order costs no sort; on a database without
the index it reads `SCAN g`, as before, with no sort either. The history query now reads
`SEARCH sighting USING COVERING INDEX sighting_posting (posting_id=?)` where it read `SCAN
sighting`, and lost its temporary B-tree for the grouping; `posting` reads `SEARCH g USING
INDEX sighting_posting (posting_id=?)`. The comments that recorded the absence
(`boundary.py:371-374`, `vedetta/facets.py:104-108`) now say that the index exists and
that the query and the measure were left as they are. Roads (b) and (c) are not taken.

Measured again on 2026-12-23, on the same copy and workstation, median of three, before
with the code of `e339a50` and after with this one. The first `connect` of the copy, which
built this index and D48's, took 0.97 s (0.94, 0.97, 0.98; an open with nothing to build
takes under 1 ms), and the file, checkpointed, went from 451,792,896 to 460,754,944 bytes:
8,962,048 larger (2.0%) for the two.

| | before | after |
|---|---|---|
| rebuild of run 91 | 101.8 s (120.4, 101.8, 99.1) | 0.108 s (0.109, 0.104, 0.108) |
| rebuild of run 96 | 14.2 s (14.42, 14.22, 14.23) | 0.012 s (0.015, 0.012, 0.012) |
| rebuild of run 12 | 7.82 s (7.98, 7.82, 7.82) | 0.565 s (0.569, 0.561, 0.565) |
| history queries of the 38 sources run 96 polled | 3.59 s (3.59, 4.81, 3.57) | 0.72 s (0.99, 0.71, 0.72) |
| the API's `posting`, for one posting first seen on run 96 | 0.210 s (0.248, 0.209, 0.210) | 0.0004 s (0.0017, 0.0004, 0.0004) |
| run 96's 10,546 sightings inserted again as a new run | 1.079 s (1.079, 1.071, 1.082) | 1.188 s (1.143, 1.195, 1.188) |

The inserts went one at a time through `connect`, foreign keys on, one commit, each time
on a fresh copy that nothing had read first: a cold start. Both sides are slower than the
0.147 s and 0.203 s above. Measured again on the same copy with the whole file read first,
so that both sides started with its pages in memory: 0.261 s (0.261, 0.479, 0.229) before
and 0.441 s (0.325, 0.685, 0.441) after, both still above the 0.147 s and 0.203 s recorded
earlier, and why is not measured. The cost of the insert depends on whether the file's
pages are already in memory, and so does what the index adds to it: 0.11 s cold, 0.18 s
warm, so 0.1 to 0.2 s for a run of about 10,500 sightings.

The same answers, not only faster ones: for runs 4, 12, 91 and 96 the rebuilt text,
subject and body as `--stdout` prints them with the clock held, has the same SHA-256
before and after, and so has the whole report; the platform is the same for all 11,406
postings those runs first saw (4,275, 4,164, 2,613 and 354, the counts `posting` gives
for them); `finished_runs` returns the same 96 rows, and the history queries and `posting`
the same answers. Tests: `tests/test_migrate_existing_db.py` (a fresh database has the
index, and one created without it gains it with every row kept) and
`tests/test_index_use.py` (the query plans, and the lowest-id sighting whatever order the
rows went in); mutants in `tests/mutations/schema_indexes.toml`. Taking the `ORDER BY`
out again is not caught: with the index or without it, the lookup meets the lowest-id
sighting first.

After a deploy, the first process to open the database through `connect` builds both
indexes, holding the write lock while it does: the interface on its first page view
(`vedetta/web/app.py:184`, and the banner every page renders, `app.py:212`), any `vedetta`
command but `check` and `api`, the daily run among them, or the review worker when it is
enabled. `/health`, `vedetta check` and `vedetta api` open read-only
(`vedetta/web/health.py:114`, `vedetta/db.py:436`, `vedetta/api/core.py:205`) and never
build them; on a database without them they answer as before, and as slowly, since no
statement names an index. Measured on a scratch database, with the build held open in a
transaction: a read-only open meanwhile reads at once, without the indexes; another
`connect` waits, since it sets no busy timeout and the standard library's default is 5 s,
and goes on when the build commits, or after 5 s raises `database is locked`. Until the
indexes exist the same holds for any `connect` while a run holds a write transaction for
longer than 5 s, where today, every object of `SCHEMA` present, `connect` does not wait.
While the build holds the write lock every writer waits, not only a `connect`. A run
already under way writes through its own `connect` (`vedetta/cli.py:103`,
`vedetta/web/app.py:548`), which sets no busy timeout, so its next write waits up to 5 s
and then raises `database is locked`; the progress lines of a run started from the
interface open their own connection with the same 5 s (`vedetta/progress.py:58`, `:96`)
and, past it, are dropped without failing the run; the review worker, once connected,
waits up to 30 s (`vedetta/review/store.py:159`, `:254`). So they are best built at a
moment chosen for them, as the review's tables were on 2026-12-21: one writing command
right after the deploy, away from a run, such as `vedetta digest --list`, which builds them
and then uses them.

Deployed on 2026-12-24, and built in production that way. After the deployment the
production database still had 45 objects and neither index: nothing had opened it
through `connect`, and starting the interface, `/health` and `vedetta check` do not. The
first writing open was one `vedetta digest --list` run by hand right after the
deployment, away from the daily run: it returned in 6.46 s, the build included, and then
the database had 47 objects, both indexes among them, and its file had grown from
494,923,776 to 504,901,632 bytes (2.0%). How long the build alone took is not measured,
and nor is a rebuild (`vedetta digest --run N`) on the production database; D48 gives the
listing before and after. `/health`, read shortly afterwards, still answered 45 objects,
its integrity check 109 s old: the object count is taken inside that check and is as old
as it (`vedetta/web/health.py:11-14`), and an ok check is reused for up to 15 minutes
(`health.py:67`) before the probe that notices refreshes it in the background
(`health.py:36-37`).

In the interface's container the command needs both paths, as
`vedetta --root /data --config-dir /data/config digest --list`. The image's entry point
passes them to `vedetta` (`Dockerfile:25`), but that container runs `vedetta-web`, which
takes its paths from the environment (`vedetta/web/app.py:43-44`, set at
`Dockerfile:23`); `vedetta` takes its paths only from its options, and `--root` defaults
to the working directory (`vedetta/cli.py:1284`), `/app` in the image (`Dockerfile:7`).
Run there without them, `vedetta digest --list` looked for the database under
`/app/runtime`, the default `runtime/vedetta.db` under that root (`vedetta/config.py:50`),
and failed on the container's read-only file system when `connect` went to create that
directory (`vedetta/db.py:404`), writing nothing. The sources runbook says so beside its
note on deploying (section 3.1).

On the production host, on 2026-12-23, on a scratch copy of its database (104 finished
runs, 25,175 postings, 870,452 sightings), inside the deployed image (SQLite 3.46.1) and
with nothing else using the file, the two indexes were built three times:
`sighting(posting_id)` in 1.55, 1.18 and 1.23 s, `posting(first_seen_run)` in 0.54, 0.55
and 0.53 s. The file, checkpointed, grew by 9,818,112 bytes (2.0%). They were created with
`CREATE INDEX` directly, under other names, not through `connect`. The tables had just
been read, so the cache was warm: a cold build is not measured, and nor is what a second
process sees during the build there. On the same copy the platform lookup of `report_for`,
as it was before the `ORDER BY`, took 11.6 s (11.57, 11.59, 11.59) before and 0.001 s at
most after for 20 postings first seen on run 104, with the same platforms; `EXPLAIN QUERY
PLAN` read `SCAN g` before and `SEARCH g USING INDEX ... (posting_id=?)` after. `PRAGMA
quick_check` said `ok` afterwards. D48 gives the counts.

### D48 — `vedetta digest --list` reads `posting` once for every run to count its postings **recorded 2026-12-23, built 2026-12-23, deployed 2026-12-24; the seeded counts open**

`status.finished_runs` (`vedetta/digest/status.py:39`) counts, for every finished run, the
postings it first saw and the workable ones, with two subqueries on `posting` keyed by
`first_seen_run` (`status.py:41-47`). Besides its primary key `posting` has two indexes,
`posting_recon` and `posting_workable` (`vedetta/db.py:134-137`), and neither starts with
`first_seen_run`. On a workstation (SQLite 3.55.0) and a copy of the production database
of 2026-12-15 (96 finished runs, 23,787 postings), `EXPLAIN QUERY PLAN` reads `SCAN p`
for the first count and `SEARCH p USING INDEX posting_workable (workable=?)` for the
second: for each run, the whole table once, and every workable posting once more. This
statement is older than D45, which added only the per-run seeded counts beside it.

Measured on 2026-12-23, median of three. On the workstation copy: the statement 1.30 s,
the seeded counts 0.62 s, `finished_runs` whole 1.98 s. On the production host,
read-only, after the deployment of 2026-12-23 (104 finished runs, 25,335 postings, the
same two indexes on `posting`): the statement about 57 s, the seeded counts about 5 s,
so `--list` takes about a minute. That is one day's measurement, three passes in a row;
the workstation runs the same statement far faster, with 6% fewer postings, and why is
not measured. The query plan on the production host was not read.

Who pays it: `vedetta digest --list` (`vedetta/cli.py:170`), asked for by hand. The API's
`runs` counts its page with one grouped query (`vedetta/api/reads.py:178-182`), and the
daily run and the interface do not call `finished_runs`. The counts only read and give
the same answer however long they take: a wait, not a loss.

Measured, not chosen: an index on `posting(first_seen_run)`, one `CREATE INDEX IF NOT
EXISTS` in `SCHEMA`, built by `connect` on the first open after a deploy (`db.py:410`),
as in D47's road (a), whose price it shares: a schema change, whose build time on the
production host is not measured. On the scratch copy it was built in 0.016 s and made the
file 176,128 bytes larger (0.04%); `EXPLAIN QUERY PLAN` then read `SEARCH p USING
COVERING INDEX ... (first_seen_run=?)` and `SEARCH p USING INDEX ...
(first_seen_run=?)`, the statement took 0.014 s instead of 1.30 s and `finished_runs`
0.56 s instead of 1.98 s, with the same rows. What remains is the seeded counts. The
other road is to leave it: a minute, on a command asked for by hand.

Built 2026-12-23 with D47's road (a), deployed 2026-12-24: `posting_first_seen` on
`posting(first_seen_run)`, beside the table (`vedetta/db.py:138-139`), built by the same
first `connect` and with the same upgrade note (D47). On the same copy `EXPLAIN QUERY
PLAN` now reads `SEARCH p USING COVERING INDEX posting_first_seen (first_seen_run=?)` for
the first count and `SEARCH p USING INDEX posting_first_seen (first_seen_run=?)` for the
second, and `finished_runs` took 0.515 s (0.662, 0.514, 0.515) instead of 1.91 s (3.37,
1.91, 1.90), median of three, with the same 96 rows. Its share of the build time and of
the file is inside D47's figures, which cover both indexes. On the production host, on
2026-12-23, on D47's scratch copy (104 finished runs, 25,175 postings), the statement took
54.5 s (54.5, 54.5, 54.6) before and 0.48 s (three times) after, with the same 104 rows;
`EXPLAIN QUERY PLAN` read `SCAN p` and `SEARCH p USING INDEX posting_workable (workable=?)`
before, as on the workstation, and `SEARCH p USING COVERING INDEX ... (first_seen_run=?)`
and `SEARCH p USING INDEX ... (first_seen_run=?)` after. Still open: the seeded counts,
which are most of what remains and were not timed there; a whole `vedetta digest --list`
with the index, not timed there either; and the production database itself, in use, where
the statement took about 57 s and which does not have the index.

Deployed 2026-12-24, and built in production by one `vedetta digest --list` run by hand
(D47). On the production database that listing took 6.46 s, the build of both indexes
included, and a second one 4.6 s, with the same output byte for byte: 105 finished runs,
90 sent, 7 nothing to report, 6 NEVER REPORTED and 2 seeded, by design. On 2026-12-23,
before the indexes, the statement alone took about 57 s there and `finished_runs` whole
about 62 s. Of the three things left open above, the whole listing with the index, on
the production database, is now measured; the seeded counts were not timed apart, and
how much of the 4.6 s they take is not measured.

### D49 — A source added to an employer already watched seeds everything it lists, including what was published while the old source was failing **open, measured 2026-12-23, recorded 2026-12-24, not built**

Seeding is decided per source, from that source's own sightings
(`vedetta/run.py:552-566`): a source with none is seeding, whatever its employer already
has on record. So a source added to an employer already watched, a second route or a move
to another platform, seeds on its first poll as a new employer's would: everything it
lists that `reconcile` does not match to a posting on record is filed as seeded and kept
out of the digest. An old source that is switched off is no longer polled (`run.py:63`),
and `close_missing` closes postings only for an employer polled on the run with every poll
healthy (`run.py:530-539`). While the old source fails, and after it is switched off, the
employer's postings stay open and what it publishes is read by nothing; the new source's
first poll then seeds it.

The one case on record, measured read-only on the copy of the production database of
2026-12-15 (96 runs). One employer's old source was polled on runs 4 to 60. Its last ok
poll was on run 49 (2026-11-02); it failed on every run from 50 to 60 and was then
switched off. A new source on another platform was first polled on run 91 (2026-12-10).
The two were never polled on the same run. On run 91 the new source created 128 postings,
all seeded, none matched to a posting the old source had recorded: 66 have the normalised
title of one of the employer's 212 older postings, 0 the same title and location, because
the two platforms write locations differently. By `published_at`, 60 were published after
run 49 began, 39 after run 60 began, and 3 on or after 2026-12-09. 2 of the 128 are
workable for the reader's profile, published 2026-11-04 and 2026-11-24 and still open on
that copy; seeded on run 91, they were named by no digest. The same run closed the 152
postings the old source had left open since run 49. In 96 runs this is the only source
ever added to an employer already watched, so these 128 are every posting seeded that way:
of the 12,239 seeded in all, 11,770 on the first run of a new employer, 341 on runs with
the seed flag, and 128 here.

Three rules, each built on a scratch copy on 2026-12-23 and run against the cases of D46
and against the 96 runs of the copy. None chosen.

- **Late promotion.** A seeded posting is reported, once, on the first later run on which
  a source that was established when the posting was created sights it. It closes the
  cases of D46 across runs when the established source eventually lists the posting under
  the same title and location: after a failure, a partial answer, a deferral, a posting
  served without a title, or a delay of one run or many. It reports nothing on run 91 or
  after, since the old source never answered again, and it leaves the same-run case to one
  of D46's roads. The 96 runs rebuild as they were sent. 114 lines added and 17 removed in
  five files. The price: it was built with an index on `sighting(posting_id, source_id,
  run_id)`, and without it the counts of `vedetta digest --list` took 12 to 14 times as
  long on the copy (38 s instead of 3.1 s); whether the index on `sighting(posting_id)`
  built for D47 is enough is not measured. A posting the reader has already handled in the
  interface, marked applied for instance, arrives under NEW AND WORKABLE. There is no age
  limit: on a scratch database, after 39 failed runs a posting months old arrives as new,
  with the new source's text and URL. And a promotion is spent without being sent when an
  established source first sights the posting on a run with the seed flag, or on a run
  that is killed.
- **Publication date.** What a new source of an employer already watched creates is new
  when its `published_at` falls on or after the UTC day of the last ok poll of one of the
  employer's established sources, and seeded otherwise. On run 91 it would have reported
  60 of the 128, 2 of them workable. 95 lines added and 15 removed in three files. The
  price runs both ways. It hides: of the 11,548 postings that established sources created
  on ordinary runs on the copy, the nearest thing on record to genuinely new postings,
  9,461 carry a date on or after the day of their source's previous ok poll, so about one
  genuinely new posting in five would stay hidden. And it floods when a date does not mean
  first publication: the Workday adapter turns "Posted 30+ Days Ago" into today minus 30
  days (`vedetta/adapters/workday.py:429-434`), so after a gap longer than 30 days a whole
  Workday catalogue passes. On a scratch database 7 of 7 postings were reported, one of
  them mailed 88 days before; on the copy the four Workday catalogues seeded on run 15
  carry exactly that date on 47 of 125, 106 of 364, 63 of 115 and 89 of 167 postings. It
  relies on `published_at` never changing, as today: it is written once, in the insert
  that creates the posting (`run.py:412-419`). A rebuilt run 91 would change, 60 postings
  out of seeded.
- **No seeding for an employer already watched.** A source is seeding only when no source
  of its employer has a sighting, so everything the new source creates and `reconcile`
  does not match is new. It closes every case, in the sense that the posting is reported
  at least once, and makes D46's roads unnecessary: all sources of an employer share one
  state on a run. 16 lines added and 4 removed in two files. On run 91 it would have
  reported all 128, 2 workable and 126 excluded by the profile. The price is noise without
  a sign. Postings already on record come back, since the two platforms write locations
  differently: 66 of the 128 carry an older posting's title, and 21 of those older
  postings were mailed in digests of runs 17 to 46. So does a posting with an identical
  title and location when the copy on record is a duplicate by location, because rule 2
  matches only postings whose `dup_of` is NULL (`run.py:378`), and on the copy 3,064 of
  the 11,081 open postings carry `dup_of`. The largest digest measured: a new route for
  the employer with the most open workable postings on the copy, 91 of its 1,388, matching
  none of them, would report about 91 workable postings in one day. A rebuilt run 91 would
  change, 128 postings out of seeded, and `vedetta digest --run 91` would mail them.

What none of them does. None sends the 2 workable postings of run 91: publication date and
no seeding change a rebuilt run 91, but that run is recorded as sent, and `vedetta digest
--run 91` would mail with them everything else the rule changes. None touches the first
run of a brand-new employer, which seeds by design, or a new source registered under
another employer key, which is a new employer to all three. None matches across platforms.
Matching on the title alone against the employer's open postings is an idea, not built: it
would have matched 61 of the 128 (66 against all its older postings), none of them
workable, and 13 of the 66 were published after the last day the old source listed that
title, candidates for a wrong merge.

Not known: how often this happens, from one event in 96 runs; how real adapters behave,
since every case ran with fake boards; and what each platform means by its date, first
publication or last change, which is not verified and which no test fixes.

### D50 — Nothing stops the example watchlist being synced into a populated database **open, recorded 2026-12-29, not built**

With no `watchlist.yaml` in the configuration directory, the program reads the shipped
`watchlist.example.yaml` instead (`_pick` in `vedetta/config.py`), and every run syncs
it before polling. On a database that already holds the real employers this adds the
example's employers and sources, two of them verified, and they are polled from the next
run on, while every real row stays polled too: the sync only inserts and updates. A
deleted or renamed `watchlist.yaml` is enough to get there.

Since ADR-0024 the digest names every real row as STILL POLLED, NOT IN THE WATCHLIST FILE
under "(read: watchlist.example.yaml)", so the case is visible on the first run. It is
not prevented. A guard would refuse to sync the example into a database that holds
employers the example does not name, and say why. Not built: what the refusal should
stop (the sync, or the whole run), and how a fresh installation that starts from the
example passes it, are still open.

## Deliberately not doing

| Not doing | Why |
| --- | --- |
| Authentication on the interface | Unnecessary while it is reachable only through the tailnet, which is already authenticated. Needed the moment it binds to the LAN. |
| Automatic application / autofill | What Simplify does. Out of scope by design: the tool notices, the human decides and acts. |
| Scraping aggregators or social networks | ADR-0005, plus a standing rule against automating one particular network. |
| A fit score from a model on the list or in the digest | ADR-0006, amended by ADR-0018. A label can be argued with; a score on the list has to be trusted. What exists instead is optional and off by default: a score and a recommendation on a page of their own and nowhere else, added up by visible arithmetic from marks each shown with the advert's words where it has them (ADR-0018). |
| Kanban drag-and-drop | The stages are worth stealing (B6); the drag interaction is not, and it would need keyboard alternatives for no real gain. |
