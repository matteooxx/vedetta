# Changelog

Append-only. One line per change, newest at the bottom.

- 2026-10-06 — Project documentation created. Scaffold, ADR-0001 through
  ADR-0004, and the step-A platform envelope. No application code exists yet and
  the app idea has not been disclosed.
- 2026-10-06 — Idea disclosed: a job-search monitor that watches employers' careers
  pages and emails new postings. Brainstorming session S01 opened with ten design
  tensions. Feasibility of the central mechanism probed live against two hiring
  platforms and confirmed. The operator's existing targeting rules, trackers and
  application history read and digested privately — they turn out to be the
  matching rulebook the app needs, already written.
- 2026-10-06 — Four product decisions taken (ADR-0005 to ADR-0008) and step B
  drafted as a press release and FAQ. Scope pruned: seven candidate features
  explicitly deferred or rejected with reasons. Five open items remain before the
  draft becomes the plan, the first of which is the name.
- 2026-10-06 — Named **Vedetta**; project directories renamed from the placeholder.
  Tracker access decided (synced copy, parsed). Platform census run over 78
  employers in two passes: 33 confirmed reachable, and four adapters cover 32 of
  them. Five automatic matches turned out to be vendor demo boards, which settles
  that watchlist entries must be human-confirmed rather than auto-discovered.
  Twenty-six new European employers proposed with verified feeds.
- 2026-10-07 — Researched local AI scraping and prior art (brainstorm S02). Finding:
  an AI scraper would help only with the unstructured minority of sources, and
  `ats-scrapers` (MIT, PyPI) may remove most of that gap deterministically — it
  names first-party adapters for four of the employers the census could not reach.
  changedetection.io assessed as a real alternative for the watching half and no
  help for the triage half. Simone Rizzo'''s models evaluated and found not
  applicable here. No decision taken.
- 2026-10-07 — Evaluated `ats-scrapers` against the 40 unreached employers. It
  resolves 35 and fetches live postings for 16 of them, taking total coverage to 49
  employers across five core adapters. Three of its matches were different companies
  entirely, one of them a road-paving contractor returned as an asset manager. The residual
  gap turns out to be discovery rather than extraction, which weakens rather than
  strengthens the case for a local AI scraper. Recommendation: reference
  implementation and discovery aid, not a runtime dependency.
- 2026-10-07 — Researched and prototyped discovery (brainstorm S03). Fingerprinting an
  employer's real careers page identified 9 of 24 employers that had defeated both our
  own probe and the library, corrected 4 of the library's wrong answers and found 2 it
  did not know. Confirmed live: one employer on a different platform entirely (127
  postings) and one under an unguessable identifier (208 postings, where a guess
  returned zero). Phenom emerged as a five-employer platform. Running total of
  employers confirmed reachable: 51. Resource limits relaxed on the operator's
  instruction, and a hardware-horizon register opened to separate what is deferred by
  hardware from what is deferred by decision.
- 2026-10-07 — Four structural directives from the operator recorded as ADR-0011 to
  ADR-0015, with ADR-0006 amended to permit extraction and labelling by an optional
  external AI worker while still forbidding fit verdicts. Step E completed: 16 domain
  events, an 11-table schema whose plural relations encode the redundancy policy, four
  reconciliation rules in strength order, and three configuration files with a rule
  language whose `unless` clause carries the required-versus-asset distinction. Step D
  scoped to one adapter, one employer, three rules and one email.
- 2026-10-07 — Remaining discovery techniques implemented and run together. Found a
  platform-independent path — sitemap plus schema.org JobPosting on detail pages — that
  needs no API, tenant or identifier, and confirmed it on six more employers including
  one the library had returned as a road-paving contractor. Total reachable: 57. DNS
  CNAME fingerprinting kept but recorded as a low-yield bonus (1 of 21). Two
  self-inflicted false results from a global job-URL filter, wrong in both directions,
  established that the URL pattern is per-source configuration; the schema now carries
  it.
- 2026-10-07 — **Step D deployed.** Dataset `tank/vedetta` with a 14-day daily
  snapshot task, a hardened container, a runner script kept in the dataset rather than
  on the dying boot pool, and a daily cron job at 05:00 UTC. Verified live through
  nine checks, including per-source seeding: 4275 existing postings recorded silently
  from 19 new sources while 0 were reported as news. Running it found three real
  defects a review had missed — cluster rules matching description boilerplate (a
  "Senior Backend Engineer" labelled early-career), a level signal outranking a role
  match (a renewals manager above an SRE), and seeding keyed off whether mail had been
  sent, which would have made a mail outage silent forever. All three fixed, with
  `field` scoping and per-rule `weight` added to the rule language. Mail credentials
  are the only thing standing between this and a working daily digest.
- 2026-10-07 — Web interface deployed as the `vedetta-ui` Custom App, so it appears on
  the server's Apps page; the watch stays a cron job on purpose, because a UI outage
  must not become a silent digest outage. The interface edits the same YAML files a
  person edits over SSH: one source of truth, with comment-preserving writes,
  concurrent-edit detection, validation before writing and a backup on every
  overwrite — 14 new tests, 26 in total. Configuration moved out of the git worktree to
  a directory the interface can write. Reachable over the tailnet only. A run during
  testing found 1 genuinely new posting.
- 2026-10-07 — Added `profile.yaml`: the structured facts about the reader (languages,
  work authorisation, level, geography) that decide whether a posting is workable.
  Resolves the reported problem — a list of thousands of postings mostly ruled out on
  paper — without breaking the never-hide principle: excluded postings are counted,
  explained and one click away, and the count is always on screen. Live result: 4,617
  postings, 273 workable. Also `vedetta relabel` (labels are a cached judgement, so
  editing the rules otherwise appeared not to work), additive schema migrations, and
  an interface pass against the Web Interface Guidelines. Running it found three bugs:
  duplicate `style` attributes hiding the triage state, `accept_level` tested before
  `reject_level`, and the profile labelling the right *level* as a role cluster — which
  let "Trainee Accountant" through as workable. Backlog of 18 further improvements
  written up in `improvements-backlog.md`.
- 2026-10-07 — Faceted multi-select filtering on the postings page. Location is now a
  queryable dimension: `vedetta/places.py` turns a free-text location into normalised
  places (a posting naming several appears under each), with remote and hybrid recorded
  as flags rather than places, and an unrecognised place kept rather than dropped —
  dropping it would make the posting unfilterable, which is a quiet way of making it
  invisible. Facets: location, employer, working pattern, published-within, label and
  triage, each multi-select, each counting its own options against all the *other*
  filters so a group showing zero means something. Values within a facet union; facets
  intersect. Everything is in the query string, so a filtered view is a shareable URL.
  Labels and employer names on each card are clickable filters. Added a *Re-apply
  Rules* button, since editing the profile without it appeared to do nothing.
  28 new tests, 54 in total.
  **Two known extraction defects, seen live and not yet fixed:** "Work From Home"
  leaves a spurious "Home" place (62 postings), and "N/A" splits into "N" and "A"
  (12 each). Both are noise entries in the location facet, not wrong filtering — add
  them to the NOISE set in `places.py`.
- 2026-10-07 — Cleared the two location-facet defects noted the day before, generally
  rather than case by case: a fragment under two characters is never a place, and
  home-based phrasing sets the remote flag instead of becoming a place called "Home".
  Then built the **sitemap + schema.org adapter**, the first path that does not care
  what software an employer bought: the sitemap is the posting list, so "what is new"
  is a set difference over URLs and detail pages are read only for genuinely new ones.
  Verified live — first pass 60 s for 66 postings, second pass **0.9 s** with zero
  detail fetches and zero false closures. Six employers enrolled with per-source URL
  patterns confirmed against their real sitemaps (Example Alder, Example Birch,
  Example Cedar, Example Elm, Example Fir, Example Hazel); the remaining
  five seed on the next scheduled run. 71 tests. New finding recorded as B2b: schema.org
  addresses often omit the country, so country-name exclusions miss them and the posting
  stays workable — safe by design, but it needs city and state names in the profile.
- 2026-10-07 — Mail recipient set to the operator's job address, with a **fallback
  transport** in the runner: Gmail SMTP needs an app password only he can generate, so
  until one is in place the digest goes out through the server's own already-working
  mail configuration. The fallback disappears the moment an app password is added.
  Then the **SmartRecruiters and Workday adapters**, taking the platform count to four
  and covering 36 confirmed sources across 39 employers; the known-keys and
  detail-budget pattern moved onto the base interface and the platform special case
  went away. Two Workday traps found by running it, both yielding a quietly partial
  board: `total` is reported on the first page only (40 postings returned of 127), and
  multi-site postings hide behind "2 Locations" with no parseable place (42 of 127).
  Both fixed; a short read now raises rather than passing for a small board. Also a
  runner defect: an interrupted run left a named container behind and the next run died
  on the collision — and the first fix for it would have killed a *live* run, because a
  missing lock file is not proof nothing is running. 95 tests.
- 2026-10-07 — The filter panel now scrolls independently: sticky positioning alone
  meant that once the facet list outgrew the viewport, reaching the bottom filters
  required scrolling past every posting. Separately, the dashboard was reporting
  fifteen sources as failing when none of them were: the interface container kept
  running an older image after the new adapters were built, so its *Run Now* really
  had no adapter for sitemap, SmartRecruiters or Workday — and "no adapter for
  platform X" reads exactly like a fault at the employer's end. The error message now
  says the source is fine and the image is stale, and the dashboard checks its own
  build against the configured platforms and warns when it cannot speak to one. A
  stale container was otherwise invisible until someone misread its output.
- 2026-10-07 — Surveyed comparable tools and wrote up `competitive-review.md`. Two
  findings shaped it. JobFunnel, still the top result for open-source job scraping, has
  been archived read-only since December 2025 — this niche has no maintained incumbent,
  and the way it died is an argument for the adapter-per-platform structure. And
  JobOps, the closest cousin, has one idea worth taking: it watches the mailbox for
  recruiter replies, which addresses a gap that is measurable here (more
  than half of the recorded applications sit with no outcome at all). Salary was investigated against the live
  platforms rather than assumed: despite the EU Pay Transparency Directive being due
  7 June 2026, **no** platform supplies it structurally — not Greenhouse, not
  SmartRecruiters, not schema.org on a live page — and it appears in the description
  text for 13 of 40 postings sampled, all US roles. So it is proposed as a rule, not a
  field, with the absence of a range on an EU posting as the more interesting label.
  Seven proposals, five rejections with reasons.
- 2026-10-07 — Five of the six approved review items built and deployed. **Signals**
  (`/insights`) derives who is actually hiring, reposts carrying what you decided last
  time, and postings open past 90 days — all from data already collected, fetching
  nothing. **Saved views** are named filter combinations living in `settings.yaml`,
  written through the editor's validate-and-back-up path with comments preserved.
  **Triage became an ordered ladder** with an append-only history that survives a
  clear, because three flags could not answer what is in flight. **Technology
  comparison** reports which of a posting's terms are on your list and which are not,
  as a new filterable facet — a difference, never a score. Salary extraction was
  declined: the EU directive is not live on any European portal yet. Mailbox watching
  is next and is blocked only on a Gmail app password. 132 tests.
- 2026-10-07 — Mailbox reading built, completing all six approved review items.
  Read-only IMAP (`select(readonly=True)` plus `BODY.PEEK`, so nothing is marked read
  or moved), classification by ordered rules over sender and subject rather than by a
  model, and only the derived observation stored — the table has no column for a
  message body, which is the guarantee rather than a promise. An observation proposes
  a stage and a human accepts or overrides it; nothing moves a stage on its own, and
  it never writes to the hand-written application records. An unmatched message is
  shown as unmatched, because a rejection attributed to the wrong employer is worse
  than one attributed to none, and matching is narrowed to employers actually applied
  to. Blocked only on a Gmail app password — the same secret that lets the digest
  send. 162 tests.
- 2026-10-07 — **Mailbox reading removed** at the operator's request, the same day it
  was built: module, routes, template, table, command, settings and tests. The code
  worked; it is gone because reading a mailbox was not wanted, which is a better reason
  to delete code than most. The gap it addressed remains open and is recorded as such.
  **Digest delivery moved to the machine's own mail configuration**, which already
  sends the server's alerts — so the application now holds **no credential of any
  kind**. The split that makes it work is also better than sending directly: the
  application queues the digest to an outbox and the runner delivers it and records the
  delivery, so an undelivered digest is retried rather than lost, and `vedetta outbox`
  makes the queue inspectable because a fault nobody can see is the kind this project
  is organised against.
  Seeding finished in the meantime: **8,876 postings, 446 workable, 28 of 36 sources
  polled.** The eight unpolled are the SmartRecruiters and Workday sources added after
  that run had already started. It failed only on its final step — on the SMTP
  authentication this change removes the need for.
  And a test file that should have existed already: removing the feature also removed a
  helper the other views used, and the entire interface returned 500 on every page while
  142 tests stayed green. The units were covered; nothing checked they were still wired
  together. `tests/test_web_routes.py` now walks every route, and was verified to fail
  when that helper is taken away again. 162 tests.
- 2026-10-08 — **Run Now reports its progress**, which the operator asked for: clicking
  it used to hold the request open for the whole run — a second on a quiet day, four
  minutes on a busy one — behind a blank page, where a slow run and a dead one looked
  identical. The run now happens in the background and the request redirects to a
  progress page. Two levels of reporting, because one is not enough: which source it is
  on, and how far through that source, since a sitemap source with 300 job pages to read
  otherwise shows nothing for twenty minutes. A heartbeat matters as much as the
  progress — a run whose process dies is still marked running in the database, so the
  page calls it interrupted once the heartbeat goes cold rather than leaving the reader
  to wait and see. Reporting can never fail a run: the reporter swallows its own errors
  and uses its own short-lived connection. 180 tests.
- 2026-10-08 — **A silent loss, found while checking that work.** The notice saying
  "the digest for this run is queued" did not appear on the finished page, and the
  reason was that it was true of nothing: a run started from the interface did the
  polling, the reconciling and the labelling, and then queued no digest at all. The
  postings were recorded correctly — which is what makes the loss permanent, because
  they are no longer new, so the next scheduled run finds nothing to report. Press the
  button, 117 postings arrive, and nobody is ever told about any of them.
  The expensive error is the false negative and a false negative is silent: that
  sentence has been the governing principle of this project since the first brainstorm,
  it is why every poll writes a row and why nothing is ever hidden rather than folded —
  and the defect arrived anyway, by the newest code path, in the one step no second
  source was watching. Redundancy was built across the adapters, where two platforms
  can disagree. It was not built across the two ways a run can start.
  Fixed by giving the two callers one shared function (`digest/dispatch.py`) instead of
  a copy each, so they cannot drift apart again. A run from the interface is also no
  longer marked finished until its digest is queued, because the progress page stops
  refreshing the moment the run ends and a digest queued after that is one the reader
  never sees mentioned.
- 2026-10-08 — **A lost digest can now be rebuilt** (`vedetta digest --run N`,
  `--list`). Everything a digest says is still on disk — `posting.first_seen_run` says
  which run saw a posting first, and the labels, places and skills were all stored — so
  a report can be reassembled and sent late, and late is a great deal better than never.
  `--list` shows which runs found postings and reported none, separating those from
  seeding runs, which report nothing by design and would otherwise bury the real losses.
  A rebuilt digest says so in its subject line and in its first paragraph: it looks
  exactly like a live one, and acting on it as current means applying to postings that
  may have closed weeks ago. Nine runs turn out to be in that state, 483 workable
  postings in total; the two from today (290 and 117 postings, 28 workable) have been
  rebuilt and queued. The rest are from the enrolment days, when sources were being
  added in batches, and are better left as database history than mailed as news.
  Two mistakes worth recording. The rebuilt reader read `blocked_by` as JSON; the
  application writes it as a `"; "`-joined string. It raised on the first real database
  and passed in the test, because the test had written the row itself, in the format the
  reader expected rather than the format the application produces — a test can only
  confirm a format it did not invent. And the suite had been quietly polling two
  employers' job boards over the network since the first route test, because the shipped
  example watchlist has two verified sources in it; worse, that made the test run report
  itself as seeding, which hid the very behaviour the new test existed to check. Tests
  now use a configuration whose sources are deliberately unverified. 188 tests.
- 2026-10-09 — **Three fixes from the backlog: B8, B9, B10.** The third turned out to be
  the symptom of something much larger.
  **B8, a board that changes while being read.** A poll now has four outcomes, not
  three: `ok`, `empty`, `partial`, `error`. Workday's guard refuses a listing shorter
  than the total the board declared, because 40 postings of 127 once came back
  silently — and then a run reported `387 of 388`, one posting taken down during the
  minute it takes to walk a board twenty at a time. All 387 were thrown away and the
  digest said "1 source failing", which is how a reader learns to stop reading failure
  notices. `partial` has to behave correctly in two directions at once: the postings
  are kept and reported, **and** nothing may be closed, because a posting absent from a
  short listing may still be open and the shortfall says nothing about which one it
  was. Tolerance is two postings or one percent, whichever is larger; 40 of 127 still
  fails by a wide margin. The digest calls it SHORT and keeps it out of the subject
  line on purpose.
  **B9, "asks for more years than you have: 40".** Example Alder writes its age,
  "40 years of ...", into its own boilerplate. The rule used the
  largest figure it found, so one stray number outranked the real requirement beside it.
  The pattern now insists on the word *experience* in either order — which meant
  `extract` had to accept a list of patterns, since the two orders cannot share a
  capture group — and the gap between number and word allows no digit and no sentence
  end. Without that last part, "a 30 year old company seeking 6 years experience"
  reached the word from the 30, reported 30, and because matches do not overlap it
  swallowed the 6 that was the real requirement. `compare.ignore_above` drops an
  implausible figure as a second line of defence. The highest figure in the live
  database is now 20, which is a real requirement.
  **B10, a source answering in the wrong language — and the duplication underneath
  it.** The symptom was "Krakow, Pologne" and "Austin, Texas, Etats-Unis d'Amerique":
  city names survive a change of language, country names do not, so a posting in Texas
  read as "location unclear" and counted as workable. The cause was ours. Example Alder's
  robots.txt declares two sitemaps, one French-Canadian and one English, and the
  adapter follows what robots.txt declares — right for `sitemap-jobs.xml` beside
  `sitemap-pages.xml`, wrong for two translations of one board. **Every Example Alder
  opening was stored twice**: 2,752 rows for 1,376 real jobs, under two URLs, with
  locations in two languages that reconciliation had no way to match. The digest had
  been reporting the same opening twice, in two languages, as two new jobs.
  Example Fir was doing it too, with three.
  Fixed at three depths. The adapter follows one translation per sitemap, chosen by the
  source's `language`, and says which it skipped; two sitemaps count as translations
  only if they end in the same file name *and* one carries a language code, so
  `/sitemap.xml` beside `/news/sitemap.xml` keeps both. Example Alder's
  `job_url_pattern` is pinned to the English path, which is the tightest place to pin
  it. And `vedetta dedupe` folded the 863 pairs already stored, proven two ways —
  matching normalised places, or a matching job identifier with its trailing language
  marker removed. The identifier proof exists because Example Alder translates the
  city as well, and Bruxelles does not normalise to Brussels; without it two thirds of
  the real pairs stood. Nothing was deleted: each duplicate is linked through `dup_of`
  and closed. Two more defects fell out of verifying this. The profile was matching
  location rules by raw substring, so a profile excluding "United States" caught
  "Austin, Texas, United States" and missed "Denver, Colorado, USA" entirely — 26
  postings in a country the reader cannot work in sat in the workable list. Fragments
  are now judged by their canonical place names too. And every excluded posting read
  "matched none of your target role clusters; matched none of your target role
  clusters", because `blocked_by` recomputed a label the labeller had already added.
  One mistake of mine, caught live and worth recording because it was the same class of
  error as the thing being fixed. The first version inferred "the listing is incomplete"
  from *any* adapter note existing. The sitemap adapter then reported, correctly and on
  every run, which of two translated sitemaps it had followed — a complete listing with
  something worth saying — and Example Alder was marked `partial` for it. Since
  `partial` blocks closures, **Example Alder would never have closed a posting
  again**, silently, for a note that recurs forever. The two are now separate:
  `note(...)` says something happened, `note(..., incomplete=True)` says what may not be
  concluded from an absence.
  Verified live: run 22 from the interface, 34 ok and 2 short, 66 new postings, digest
  queued, no "failing" in the subject line. 254 tests.
- 2026-10-09 — **Regions, legal blocs, and a country from a city** (B2b, closed). The
  operator proposed a continent filter. Measuring first showed it would not fix B2b —
  a posting reading "San Francisco" names no country, so it names no continent either —
  but that it would fix something larger and half invisible. **184 of 416 workable
  postings had no location verdict at all**, 44%, and a rule naming countries could
  reach none of them: 95 named a city and no country, 63 named no place at all but a
  region ("Home based - Worldwide", "Home Based - APAC; Home based - EMEA"), 10 named a
  country nobody had listed, and 16 said "N/A". The 63 were reachable by nothing except
  a region vocabulary — `EMEA` and `APAC` were in the *noise* list and being discarded.
  `EU`, `EEA`, `Schengen`, `Europe`, `North America`, `South America`, `Americas`,
  `Asia`, `Middle East`, `Africa` and `Oceania` can now be written wherever a country
  could. The live profile went from thirty-nine excluded countries to five lines, and
  `EU` brought in Greece, Hungary and Bulgaria, which the hand-written list had missed
  and which were therefore counting as workable by accident. The blocs matter more than
  the continents here: `Europe` includes the United Kingdom and Switzerland, where this
  reader needs sponsorship, so those stay named individually under `conditional`.
  A region *in a posting* gets a **derived** verdict rather than a configured one — the
  best verdict among the countries in it, which is the rule already used for a posting
  with several locations. EMEA contains Italy, so a role open to all of EMEA reads
  acceptable; APAC contains nothing acceptable, so it reads excluded. Capped below
  `preferred`, because a worldwide-remote role is not *in* Dublin, it merely allows it.
  And a specific rule now beats a region: with `EU` acceptable and `United Kingdom`
  conditional, a London posting stays conditional, or the broad rule would silently
  erase the visa warning on the narrow one.
  City-to-country runs only where no country is named and says so in the label —
  "outside where you can work (United States, inferred from San Francisco)". Thirteen
  cities are excluded from the table by name with the reason beside them, because
  London is in Ontario as well as England and Georgia is a country as well as a state.
  **The method mattered more than the feature.** The change was predicted against the
  live database before it was allowed to touch it — every open posting judged under
  both the old and the new profile, with the postings that would move from workable to
  excluded listed individually, because that is the expensive direction. The prediction
  found five defects that the test suite had passed: `EU` matched as a substring inside
  "Eus\u00e9bio, Ceara, Brazil" and "Seoul Teugbyeolsi", making a Brazilian and two
  Korean postings acceptable; "South Africa" and "South Korea" lost their first word to
  the direction-word filter and became "Africa" and "Korea", the first of which had
  just become a region name and was about to start deciding continents; Georgia was
  excluding US postings as Asian; "Türkiye" and "IND.Pune" matched nothing. All five
  are now tests. A prediction run is cheap and it is the only thing that looks at the
  data the change will actually meet.
  Result: 21 of 415 workable postings have no location verdict, and 16 of those name
  nothing a human could place either. The count of workable postings barely moved;
  what changed is which ones — roughly 124 roles in the Americas, Asia and the Gulf out,
  96 in EU countries nobody had listed in. 320 tests.
- 2026-10-09 — **The location filter is a tree, and its counts are now true.** The
  operator noticed EMEA 26 beside Ireland 43 beside Dublin 37 and asked for the filter
  section to be reworked, with options to choose from. Four were mocked up against the
  real data; the tree was chosen, along with three fixes to the values.
  The diagnosis was worse than the symptom. Mixing three levels in one list ordered by
  count was the visible half: Dublin is inside Ireland, so picking both found nothing
  that Ireland alone had not. The invisible half was that the country counts only
  counted postings that wrote the country's name — Germany said 11 while Berlin alone
  had 17, and rolled up it is 24. So selecting a country had to start matching what is
  inside it, which is a change to the query and not to the display: otherwise the
  honest count would have been a lie.
  The hierarchy is a table rebuilt beside the places, not a calculation hidden in a
  query, so a reader can look at it and ask why Dublin sits under Ireland. The parent
  comes from the static table first and from co-occurrence in the postings second —
  London and Dublin are deliberately absent from the table, their names being
  ambiguous, and they are the two largest values in the whole facet. Co-occurrence
  requires a majority and at least two sightings; with a plurality it placed "Oeiras"
  under Poland on the strength of a single posting listing two places.
  Duplicate spellings now share a row: Milan and Milano, Genoa and Genova, Newcastle
  and Newcastle Upon Tyne, Dublin and County Dublin. Dublin still reads 37 rather than
  43, because all six County Dublin postings also name Dublin — the merge adds no
  postings, and saying 43 would have been the same kind of lie in the other direction.
  Built without JavaScript and without `<details>`: a link inside a `<summary>` is
  ambiguous across browsers, where a click may toggle the disclosure instead of
  following the link. A visually hidden but focusable checkbox with a CSS sibling rule
  has neither problem.
  One defect found while looking at the values, and it was not cosmetic:
  `New South Wales, Australia` was coming out as `['New', 'United Kingdom',
  'Australia']` — "South" discarded as a direction word and "Wales" resolved to a
  country, so **a Sydney posting read as British**, which for a reader needing a visa
  is the difference between two answers. The same family broke `South Carolina` into
  "Carolina" and `West Virginia` into "Virginia". A multi-word place name is now
  checked whole before anything is split. 351 tests.
- 2026-10-09 — **The configuration pages now help you write the files**, which is what
  stops people using a tool like this: the hard part was never the YAML, it is knowing
  what the keys mean. Each of the three generatable files carries a prompt to hand to
  the reader's own assistant, built from the example file on disk so it cannot describe
  keys the code does not read, with a plain-text page for selecting it whole — a copy
  button would need script and this interface has none.
  Three things decide whether such a prompt helps or produces a confident, wrong file.
  It carries the exact schema, so the assistant does not invent key names. It forbids
  guessing in the FIRST rule rather than the last — collect every gap into one list of
  questions, ask them all at once, wait, and leave a key out rather than fill it in,
  which is this project's rule about silence applied to the thing that configures it.
  And it says where the personal half comes from: a reader opening a fresh chat has an
  assistant that knows nothing about them, so it asks for a CV to be attached and
  treats memory as a bonus rather than a premise. A second version of each prompt
  appends the reader's current file for updating rather than starting again, offered
  separately because it carries their own configuration into whatever assistant they
  paste it into.
  **No prompt for the watchlist**, and the page says why where the prompt would have
  been. An assistant asked for a company's hiring-platform identifier produces one that
  looks right, and two independent automated sources each returned a different company
  than the one asked for during this project's design.
  **A Check button beside Save** (C3, in a better shape than it was asked for): it
  validates the box, writes nothing, and answers what the file would do to the postings
  already here. For a profile, every open posting judged twice and then the ones that
  would stop being workable listed individually with the rule that decided each —
  tested live against a deliberately narrow candidate, which reported 2,248 postings
  would be folded away, before anything was written. For rules, how many titles each
  new rule matches, and a rule reading 0 is the most useful line in the report: a
  pattern can be valid and still match nothing on this board. The reasoning lives in
  `vedetta/predict.py`, and `tools/predict-profile.py` now calls it rather than keeping
  its own copy.
  **And a key nothing reads is refused** (C8). `location:` where the code wants
  `locations:` parsed, saved and silently stopped every location rule from applying,
  and nothing would ever have said so. Writing the real keys down found two more faults
  the same afternoon: `trackers` is documented in the settings example and read by
  nothing, so it is now listed as reserved where whoever implements C4 will find it;
  and `extract` had become a list of patterns while the rules validator still compiled
  it as a single string, so **the rules file had not been saveable from the interface
  since that change** — it raised a TypeError instead of reporting anything. No test
  had put a shipped example file through `validate`. Two do now, one from each
  direction. 390 tests.
- 2026-10-09 — **Published**, at `github.com/matteooxx/vedetta`, MIT, 23 commits, CI
  green. ADR-0013 said from the first week that this had to be generic and publishable
  from the first line rather than retrofitted, and this is the pass that found out
  whether that was true. It mostly was: the mechanism was already in code and the case
  already in configuration, so nothing had to be torn apart. What the audit found was
  four smaller things, and the shape of them is worth keeping.
  Two were in the history rather than the working tree, which is the part that is easy
  to forget: a push publishes every commit, so a clean checkout proves nothing. A
  timestamped backup of a real settings file had been swept in before `.gitignore`
  covered that shape — no credential in it, every secret field empty as designed, but
  somebody's working file all the same. And the runner named one absolute path. Both
  were rewritten out of all 23 commits, which costs nothing before the first clone and
  a great deal after it.
  The path turned out to be a bug as well as a disclosure. `run-vedetta.sh` now derives
  its own root, with `VEDETTA_ROOT` to override, so the script a stranger clones works
  where it stands instead of only on the machine it was written for. Every privacy fix
  on this project has been like that: the thing that made it specific to one person was
  also the thing that made it worse.
  The fourth was not on any checklist. The documents quoted the author's own
  job-search statistics — how many applications, how many unanswered — as evidence that
  the problem was real. The evidence survives as a shape rather than a figure. A
  prospective employer reading this repository has no business learning how many times
  its author has been ignored.
  Also added: `LICENSE`, which `pyproject.toml` had claimed since the first commit
  without a file to back it up, and a test workflow against Python 3.11 and 3.12 — the
  oldest version the project claims to support and the one the container actually runs,
  because a claim in `pyproject.toml` that nothing checks is a guess. The 27 design
  documents moved into the repository: the code shows what was built, the records show
  why, including what was tried and rejected.
- 2026-10-09 (later) — **The documents audited against the project, after one line of
  the README turned out to be false.** The operator asked whether the platforms table
  was true. It was not: it said one adapter was implemented when four are — Greenhouse,
  SmartRecruiters, Workday and the sitemap + schema.org path, together reaching 36
  confirmed sources — and listed as unwritten the very adapter the same README spends a
  paragraph praising. Checking it properly turned up three more in the README and five
  in `docs/`, so the honest answer to "is this true?" was "no, and neither is a good
  deal else".
  In the README: the web interface was **not mentioned at all** — zero occurrences of
  "web", "interface" or "triage" — so the front page described a command-line tool and
  a reader would never learn about the filtering, the triage ladder, the insights or
  the configuration editor. Three of seven CLI commands were listed. And
  `profile.yaml`, the file that decides what counts as workable, appeared in neither
  the install steps nor the configuration table: the single most important file for a
  new user was absent from its own documentation.
  In `docs/`: the index still opened with "the app has not been named yet, and its
  purpose has not been disclosed yet" — the first thing a reader sees, in a repository
  published under that name. It pointed at a private directory on a PC that no longer
  holds it, called itself "a candidate for public publication", and left four of the
  eight documents out of its own read order. `data-model.md` described eleven tables
  where sixteen exist, including one (`source_candidate`) that was never built; it is
  now marked as the step-E design it is, with `vedetta/db.py` named as the only
  authority and a note on what diverged. Its sixteen domain events, checked one by one,
  needed no revision at all — which is the part worth noticing.
  `ADR-0002` was still marked **Accepted** while its decision had been reversed in
  full, and is now Superseded. **ADR-0017** records the publication itself: public
  under MIT with the documents included, the private half on the server, pushed from
  the server by a deploy key rather than a token, nothing published automatically, and
  every push audited over the whole history rather than the working tree.
  One finding was a gap in the publication audit rather than in the documents.
  `ADR-0002` carried two absolute Windows paths including the PC's account name, and
  the audit had swept for `/mnt/` paths on the server and never for paths on the
  author's own machine. Corrected forward, not by rewriting an already-pushed branch:
  the exposure is an account name inferable from the public one, which does not justify
  relaxing branch protection to force-push. The pattern list now covers both shapes.
  The lesson is the one the server handbook already states and this pass proves twice
  over: **a document is only as good as its last verification.** Every figure above was
  read off the live system — the adapter registry, the source counts per platform, the
  table list, the event count — and the ones that had been written from memory were the
  ones that were wrong.
- 2026-11-13 — **Phase 2, four changes.** The suite stands at 533 passed and 6 xfailed.
  **P1a, one number for the years.** `experience.max_years_requested` is gone; the gate
  reads `profile.max_years_experience` from the `profile:` block of `rules.yaml`
  (`vedetta/labels/engine.py:69`, `:133-135`). A profile that still carries the old key is
  refused, and the message says where the number lives now (`vedetta/configstore.py:267-281`).
- 2026-11-13 — **P2, one registry and declared parameters.** `ADAPTERS` lives in
  `vedetta/adapters/__init__.py` and is a single object that `run` and `configstore` reach
  (`:17-22`; `tests/test_adapter_contract.py:44-51`). Each adapter declares the source keys it
  reads in `params` (`vedetta/adapters/base.py:92-96`). `RawPosting` has a `resighting` field
  where there used to be an implicit convention, an empty title (`base.py:69-71`). The
  watchlist refuses, by name, a key the platform's adapter does not read, and for a platform
  with no adapter accepts the union of the declared ones (`configstore.py:410-437`). Two
  cases that used to vanish without a trace now leave a note, with different texts, on
  `source_poll.note`, in the report and in the digest: a new posting served with no title,
  and a re-sighting of a key the database has no record of (`vedetta/run.py:216-226`,
  `:510-521`, `:546-565`). The contract test is parametrized over `ADAPTERS`, so a new
  adapter is checked the moment it is registered; see `docs/adding-an-adapter.md`.
- 2026-11-13 — **P3, the declared parameters reach `fetch`.** A `source.params` column (JSON)
  holds the declared parameters that have no column of their own; `sync_watchlist` writes it
  and `source_dict` spreads it back (`vedetta/db.py:46-49`, `:255-257`, `:285-303`;
  `vedetta/config.py:124-126`, `:162-163`).
- 2026-11-13 — **P4, the text the engine read is kept, and `relabel` is idempotent.** A
  `posting_text` table stores, at first sight, exactly the text the engine judged
  (`vedetta/db.py:132-143`, `vedetta/run.py:473-484`). `relabel` judges again on that text
  (`run.py:626-633`). For a posting **without** stored text, rule B holds: what cannot be
  recomputed is not deleted (`run.py:591-606`), and the count of such postings is reported
  (`vedetta/cli.py:240-241`). The new `backfill-text` command rebuilds the text of
  Greenhouse postings from `raw` and reports without `--apply` (`vedetta/cli.py:245-273`,
  `vedetta/backfill.py`). Two new pages describe what these changes make easy:
  `docs/adding-an-adapter.md` and `docs/adding-a-sector.md`.
- 2026-11-13 — **A correction to two earlier entries.** The backlog item A2 and the entry
  of 2026-10-07 above ("Running it found three bugs: ... `accept_level` tested before
  `reject_level`") declare that bug **corrected. It was not.** `vedetta/profile.py:267-272`
  still tests `accept_level` first, and a strict `xfail` pins it
  (`tests/test_profile_level_and_tracks.py:69-75`). The operator's `git log -L` on the
  function shows one commit, `c499800` of 6 October 2026, which introduced it and listed
  the bug as fixed in its own message. The fix is P1b, not yet done. Older entries are left
  as written, and the correction is in `docs/improvements-backlog.md` under A2. Five more
  findings of this phase, none fixed, are D1–D5 in the same file.
- 2026-11-17 — **Four defects found while building Phase 2 released** (`5609799`,
  `59ddd2f`, `f22fa01`, `9cf9475`). An unknown rule `field` is now refused where the
  rules are compiled instead of falling back to `all`, so `field: department` says so
  rather than firing on any mention in the text (`labels/engine.py`); the daily run
  loads rules through `config.load` and never calls `validate`, which is why the
  interface alone was not enough. A tie in the place tree no longer invents a parent
  country, and four two-letter codes (`CA`, `IL`, `GA`, `NY`) are no longer read as
  countries (`places.py`, `placetree.py`, `regions.py`). `discovered_by` and
  `evidence` now reach the database from the watchlist (`config.py`). Measured on a
  coherent copy of the real database before release: of 17511 postings, **5 leave the
  default view** (one of them open, none with a triage decision) and **278 keep a more
  precise reason** — `outside where you can work (India)` becomes
  `(India, inferred from Bengaluru)`, and Colombia, Chile, Mexico, Panama and South
  Korea appear where a wrong parent used to stand. 921 Canada drops to 649, 723 Germany
  to 493, 2054 India to 1957; **666 postings had no place at all before and after**, so
  nothing lost its location. `docs/adding-a-sector.md` item 4 described this defect as
  present and now records it as fixed, struck through rather than deleted. 538 → 581
  tests passing, 6 → 5 xfail.
- 2026-11-17 — **P1b: `reject_level` is tested before `accept_level`** (`68b2b0c`), and the
  correction of 2026-11-13 above is **closed**. That entry said "The fix is P1b, not yet
  done"; it is done now, and the entry is left as written because it was true on its date.
  A title carrying words from both lists is now decided by the reject word: "Associate/
  Vice President" is rejected on `president` even though `associate` is an accept word.
  The strict `xfail` that pinned the old order (`tests/test_profile_level_and_tracks.py`)
  is removed, as that entry said it would have to be, and the suite goes from
  **581 passed / 5 xfailed to 582 passed / 4 xfailed**. Measured on a coherent copy of the
  real database before release: of 17511 postings **one** changed visibility — id 13318,
  which sat in the default view with no reason at all and now reads `the title asks for a
  level above yours (president)` — **125** gained a reason they did not have, and **126**
  had `level-suitable` replaced by `level-too-senior`. None carried a triage decision.
  Three documents that described the old order as current are corrected in the same
  commit: this file, `docs/improvements-backlog.md` under A2, `docs/adding-a-sector.md`,
  and the docstring of `tests/test_nontech_fixture.py` which pointed at the removed
  `xfail`. **This closes Phase 2.**
- 2026-11-29 — **D3 Window 1: a spent detail budget now defers a new posting, and D3 is
  partly addressed, not closed** (branch `d3-finestra-1`, not pushed and not deployed).
  Past the detail budget Workday, SmartRecruiters and the sitemap adapter no longer emit a
  new posting from its listing row: it is left out through the new `Adapter.deferred`
  (`base.py:176-201`) and the poll carries one note, "3 adverts were
  not read and not recorded on this poll: the detail budget of 150 was spent. A later poll
  reads them: <url>, <url> and 1 more". `deferred()` never sets `incomplete`, because a `partial` poll
  suspends closures for the employer; whether to flip that waits for the first real
  deferral notes. Seeding stays unlimited and a budget of `0` now means "defer
  everything". Measured on production on 2026-11-27: **no budget-thin row at all**; the 20
  listing-only rows (19 open, 1 closed) are all from source 39, runs 67 and 70, with `429`
  in the poll notes, so they come from refusals, not a spent budget, which is what Window 2
  is aimed at. **Not closed, three residues**: sitemap starvation (a binding budget leaves
  no row, so the measurement cannot see it; new backlog item D8); the detail-failure path
  still records a listing text for a body never read (`workday.py:228`, `:231`,
  `smartrecruiters.py:135`, `:138`, deliberately, as both docstrings say; the archive is
  Window 2's `reread-text`); and the note
  carries two links and a count, not every URL. The durable queue that would make this a
  guarantee is Window 3 or later and needs its own council. **One behaviour the operator
  will see change:** a deferred posting is not sighted either, and `close_missing` closes on
  `last_seen_run` alone (`run.py:403-406`), so on a board that changes its keys a posting
  past the budget is now closed and left closed until it is read back, where before Window 1
  it was re-created as a thin row. It heals when the key is read and reconcile rule 2
  matches (`run.py:249-260`). The shape to watch for is a jump in `CLOSED SINCE LAST RUN`
  for an employer in the same digest as a deferral note. Suite: **621 passed, 4
  skipped, 4 xfailed**. `docs/improvements-backlog.md` (D3, D8) and
  `docs/adding-an-adapter.md` section 5 record the same.
- 2026-11-29 — **D6: a kept numeric label's stored figure is compared with the rule's
  current threshold again, and the label goes when it no longer passes.** Before, `relabel`
  kept the labels a body had given on a posting without a text and carried the old value
  without comparing it, so raising `max_years_experience` left `seniority-threshold` on
  postings whose figure was now at or under the limit. `RuleEngine.judge_figures` and the
  public `RuleEngine.above_ceiling` are lifted out of `_evaluate_numeric`, so a kept label
  reads as the engine would have written it by construction. On branch `d6-soglia-tenuta`,
  **not pushed and not deployed**. **Operator's decision of 2026-11-27:** a stored figure
  above the ceiling is kept and counted (`kept_above_ceiling`), not dropped; the replica
  count of such rows is zero, so it costs nothing today and stays reversible. The price, which
  a test states: a textless posting keeps a `"40"` where its twin with a text has no row.
  **One-way:** a dropped label takes its figure with it, so lowering the limit back does not
  return it on a textless posting (a posting with a text gets it back). **Take the backup
  first: the only undo is restoring it, and restoring after new triage would lose that
  triage.** **Provenance risk:** a figure that came from a pre-P4 title-only relabel, from an
  older `extract` or a lower ceiling, or from a rule whose `field` has since widened (the live
  rule is `field: body`) can be dropped wrongly; `label` records no provenance; and nothing
  detects it. Suite: **681 passed, 4 skipped, 4 xfailed** (660 at `e218112`, 21 new tests).
  Evidence, in two claims. **The engine split changed nothing:** 1,319,472 cases compared with
  0 differences, run 78 (170 new postings, all with a text), and a replay over the stored
  texts of run 78 and runs 74-77 with 0 differences; those cover postings with a text only.
  **On the live configuration the patch drops nothing:** the bucket measurement (0 labels at
  or under the limit of 2) and a copy-against-copy comparison (0 differences in every table,
  the command printing 0, 0 and 0), all measured on the replica. And the defect was reproduced on
  throwaway copies with the limit raised to 8, where the old code keeps **N = 935** labels
  that are now at or under the limit and the new code drops exactly those 935. The branch
  never exercised `lt`, equality, a missing limit, or the kept-uncompared and
  kept-above-ceiling branches on real data. `docs/improvements-backlog.md` (D6, with four
  corrections to commit messages, and the new D10) records the same.
- 2026-11-29 — **D3 Window 1 and D6 are released: pushed and deployed.** This entry
  supersedes the two above it that say `d3-finestra-1` and `d6-soglia-tenuta` are not pushed
  and not deployed; both were true when written. Published from the server with the deploy
  key, as ADR-0017 says: both branch refs, and `main` fast-forwarded to `735046a`. GitHub's
  `tests` check passed on `e218112` and on `735046a`. Deployed in **two steps on purpose**,
  so that a rollback can separate them: `vedetta:rollback-pre-d3d6-20261129T2020Z` is the
  pre-release image, `vedetta:rollback-pre-d6-20261129T2025Z` is the image built at D3's head,
  and `tank/vedetta@pre-d3-d6-20261129T2020Z` is a snapshot of the whole dataset. The suite
  was run inside each image before its redeploy: **664 passed, 4 xfailed** at `e218112` and
  **685 passed, 4 xfailed** at `735046a` — four more than the 681 passed and 4 skipped on the
  author's PC, because the production-schema fixture those four tests need exists on the
  server and is not in git.
  **D6's precondition was waived by the operator**: the plan says D6 ships only after D3's
  Window 1 has shipped and a real digest has been delivered after it, and instead both
  shipped within the same hour. The price is stated rather than hidden: if the next run
  misbehaves, nothing in the digest will say which of the two patches caused it, and the two
  rollback images are what make that recoverable.
  **Step 9, on production, in order.** 9.1 `backfill-text` without `--apply`: **with text 0**,
  unreadable 0, without text 10,303 — the step's own pass condition. 9.2 the live `rules.yaml`
  still has exactly **one** rule with `extract` (`seniority-threshold`, `operator: gt`, limit
  `max_years_experience: 2`, `ignore_above: 25`, still absent from `exclude_if`), and its
  prediction is **0 dropped, 0 kept uncompared, 0 kept above the ceiling, 1,136 kept**,
  computed twice over and agreeing: once in SQL following the rule's own operator, once by
  calling the deployed `RuleEngine.above_ceiling` and `RuleEngine.judge_figures`. **Beside
  Step 0's buckets of 2026-11-27**, as that step requires: the totals are identical (1,136)
  and so is every stored figure's frequency; the only difference is the open/closed split,
  **481/655 then against 452/684 now**, which is two days of closures and not drift in the
  labels. 9.3 the backup, the only undo:
  `runtime/backup/vedetta-pre-d6-relabel-20261129T2029Z.db`, taken with `VACUUM INTO` on a
  read-only connection while the interface held the database open, `PRAGMA integrity_check`
  **ok**. 9.5 `vedetta relabel` from the CLI, not the button. 9.6 the three counts printed
  **0, 0 and 0**, equal to 9.2's prediction: the single pass condition, met. That the relabel
  wrote at all is proven separately, because three zeroes are also what a relabel that did
  nothing would print: `max(label.created_at)` moved from `2026-11-29T05:00:48Z` to
  `2026-11-29T20:32:54Z`, while 59,197 labels, 18,997 postings, 8,694 stored texts and the
  triage rows are unchanged, and the 1,136 kept labels are all still there with none at or
  under the limit. 9.7 remains: **the run of 2026-11-30 05:00 UTC must deliver a real digest
  before any other run-path patch is deployed**, which D4 is.
- 2026-11-29 — **D4: `raw` is stored whole; the 200,000-character bound is removed.** In
  `reconcile`, the only `INSERT INTO posting` stored `json.dumps(item.raw,
  ensure_ascii=False)[:200000]`: the slice ran after serialising, so an oversized payload
  was cut wherever the 200,000th character fell, usually inside a value, and the stored
  text was not JSON and looked like a whole payload. `posting.raw` is now readable JSON or
  absent: `{}` means the adapter had nothing, and a cut cell can only predate the patch. On
  branch `d4-raw-intero` (`3e66d62`, `c5000fb`, `96f784f`), **not pushed and not deployed**.
  **Operator's decision:** remove the bound rather than lower it or handle the overflow.
  **The price:** nothing caps the column now, and there is no note, no count and no check;
  its growth was written here as showing only as a larger database, which nothing
  reports (false by omission, see the correction below). **Census, read-only on
  production after run 78, 2026-11-29** (every figure from that one state): 18,997
  postings, 0 NULL, 0 empty, 0 at or over 200,000 characters, 0 that fail to parse, median
  1,051, 90th percentile 13,428, 99th 22,374, **largest 50,515**, a quarter of the removed
  bound. So the defect was real and **latent**: no cut cell exists here, and `raw = '{}'` is
  0 as well. **Weight, same state:** `posting.raw` is 97,580,125 characters, 93.1 MiB;
  `posting_text.text` is 59,261,066 characters, 56.5 MiB over 8,694 rows; `raw` weighs 1.65
  times all the advert texts while covering 18,997 rows. Greenhouse is 89.4% of it (83.2 MiB,
  7,768 postings), sitemap 9.3%, smartrecruiters 0.9%, workday 0.4%; the platforms sum to
  the total with a difference of zero, with `sighting` collapsed to `min(id)` first (an
  uncollapsed join had given 84.4 MiB and 91%). **Suite: 690 passed, 4 xfailed, 0 skipped
  on the author's PC, and 686 passed, 4 skipped on a clean clone**: the frozen
  production-schema fixture was copied from the server into `tests/fixtures/` for this work
  (schema only, no data rows, gitignored), so four tests that normally skip run here. Five
  new tests, two red before the patch; four existing tests repaired. **Mutations**, each
  applied and reverted, all six dead: M1 (restore the slice) 4 tests, M2 (`[:400000]`) 1,
  M3 (store `None` for an empty payload) 1, M4 (drop `ensure_ascii=False`) 2, M5 (drop the
  `if raw` guard) 1 with `TypeError`, M6 (`except ValueError: job = {}`) 2. **The plan's
  table was wrong twice**: it said M1 would kill 2 and M6 would kill 1. **Not established:**
  no production evidence exists yet (the replica run and the two production censuses have
  not run); the `{}` contract and the cut cell have never occurred here, so the unreadable
  paths of `backfill` and `reread` are exercised only by forged cells (checked byte for byte
  against what the old code stored, by sha256, but forged); nothing detects unbounded
  growth; and the bound never fired here. Opened, not decided: D11 (should Greenhouse's
  `raw` carry `content` at all), D12 (the `run.py:<line>` citation sweep), D13 and D14 (two
  stale test comments). `docs/improvements-backlog.md` (D4, D11-D14) records the same.

  **Correction to the entry above, same day, same branch.** Figures: the suite is **692
  passed, 4 xfailed, 0 skipped** after `a63b9ee`, and D12's counts were wrong (measured at
  `a63b9ee`: 36 citations, 38 with continuations, 8 files, 4 in `vedetta/reread.py`; `c5000fb`
  said 39 and `bc96d75` said 38 and 40, 9 files, five in `reread.py`, which is three
  figures from different moments reported as one). On a clean clone the suite is **688
  passed, 4 skipped, 4 xfailed**, which supersedes the 686 carried by the messages of
  `a63b9ee` and `c8f776c`; the 686 in the `bc96d75`-dated entry above is correct for that
  commit. D14's comment is false for both frozen schemas, not only
  production: neither has `source.params`. Claims that were false: (1) `96f784f` said `raw`
  is the whole platform payload; in fact the sitemap adapter stores the item without its
  `description` key, which it already folded into the text (9,284 of 18,997 postings), so
  `raw` is the payload as the adapter chose to keep it. (2) `96f784f` said the
  four `[prod]` tests are schema-text comparisons; one compares `sqlite_master.sql` for known
  tables, one only for an orphan table, two compare rows and insert. The fixture buys a run
  against a production-shaped database. (3) "Its growth shows only as a larger database" was
  false by omission: `facets.py` selects `p.*` for up to 200 rows per `/postings` page and
  `digest/rebuild.py` once per run, so every cell passes through memory; low impact at today's
  sizes, and nothing measures it. Also not established: the schema contract comment never
  reaches production's stored schema text (`CREATE TABLE IF NOT EXISTS` is a no-op on an
  existing table), and the 150,000-character forged cell was deliberately not a shape the old
  code produced, so the sha256 equivalence covers only the forgeries cut at 200,000. **A
  seventh mutation, found by the final review and closed:** deleting the `if raw` guard in
  `reread._entry` left the suite green, and without it a NULL `raw` raises `TypeError`
  (`json.loads(None)`), which `except ValueError` does not catch, stopping the whole
  `reread-text` command. `a63b9ee` added two tests, one on the function and one end to end,
  both dying to that mutation with that `TypeError`; the gap was a missing test, where the
  plan asked for a comment that already existed.
- 2026-11-29 — **Run 79: the first production run with the new image delivered a real
  digest; two entries of the record corrected.** `trigger=schedule`, `finished`, started
  22:41:04Z and finished 22:41:59Z, **`digest_sent=1`**; the log says the digest was
  queued for the host transport and then delivered through it, so both the delivery and
  the recording of it worked. It was triggered by hand with the machine's own runner,
  which is what cron executes, instead of waiting for 05:00 UTC. Measured read-only by
  the orchestrator, before and after: postings 18,997 to 19,016 (19 new); `posting_text`
  rows 8,694 to 8,713, all 19 new postings having one; postings with no stored text
  10,303 before and after; `triage` rows 2 before and after; open postings 8,842 to
  8,822 (76 closed, so by arithmetic 37 reopened); labels 59,197 to 59,253. None of the
  19 new postings has a NULL or empty `raw`. D6's invariant holds: zero
  `seniority-threshold` labels at or under the limit on postings with no stored text.
  **D6's step 9.7 is satisfied**, so the gate on deploying a further run-path patch is
  closed. **D4 is still not deployed**; tasks 13 to 17 of its plan (the replica run, the
  pre-deploy census with its stop condition, the deploy, the post-release census) have
  not run.

  **Corrections.** Three times this day a fact measured on the replica was written into
  the record as a fact about production, and a fourth error of the same kind was made
  while writing this correction and caught before it reached a reader; the replica is
  production plus one hand-triggered run and its run numbering collides with
  production's (production's run 78 ran at 05:00:04Z, the replica's at 13:18 by hand),
  so "run 78" was true of both and meant different things. (1) D3's decision 2 was said
  to wait for deferral notes that did not exist: on production there are exactly six
  notes on every run from 70 through 79, the same six each time, four of them deferrals.
  (2) D10 called `example-rowan`, `example-oak` and `example-pine` dead for
  fourteen runs. They answer HTTP 429 with no `Retry-After` (`example-rowan` and
  `example-oak` at offset 0 of the listing, `example-pine` at offset 60), for
  sixteen consecutive runs, 64 through 79, last successful poll at run 63. (3) The
  operator was told sixteen times, not thirteen of fourteen: `digest_sent` is 1 on all
  of runs 64 to 79. (4) Production's run 78 brought 29 new postings, not 170; the
  two-week backlog is a replica result and has not arrived in production. (5) Run 66 was
  a total outage on production (0 ok, 35 errors, 0 new) and still delivered a digest.
  (6) Production's own figure for the set the replica's 418 described, which was
  correctly labelled and had no production counterpart: 581 open postings last sighted
  in run 63, all from the four Workday sources, and 733 with no sighting since run 64,
  the other 152 being last sighted in run 49, cause not yet established and no source
  named; the throttling explains 581 of 733. The unlabelled "Run 78 closed 163" is the
  live example of the run numbering collision. The table of runs 62 to 79 is in D10.
  Observed, no conclusion: since run 64 `example-spruce` answered `ok` on all three
  runs started off the 05:00 slot (67, 70, 79) and `error` on all thirteen started at
  05:00; the other three sources fail off-slot too. A figure in the record should name
  its database and, for a run, whose run it is.

  **Found: a silent gap inside a successful read.** On run 79 `example-spruce` reported
  `outcome=ok`, `item_count=176`, with a note that 12 requests were refused with 429 and
  not asked again; nothing marks the run or the source incomplete. Across runs 70 to 79
  `ok` with a 429 deferral note occurred twice, run 70 (11 deferred, 182 items) and run
  79 (12 deferred, 176 items); on the other eight runs `example-spruce` errored
  outright. Run 79 ran at 22:41 UTC rather than 05:00 and is one of those two runs.
  Whether to set `incomplete` is the operator's decision; none is taken. Recorded under
  D3's decision 2 and D10 in `docs/improvements-backlog.md`.

## 2026-11-30 — D4 in production: `posting.raw` is stored whole

`00941b8` built, tested inside the image, and deployed. The writer of `posting.raw` no
longer cuts `json.dumps(item.raw)` at 200,000 characters: the cell is readable JSON, or
the text `{}` when the adapter had nothing. A bounded fragment of JSON, which no reader
could tell apart from a whole payload, can no longer be produced; a cut cell can only
predate this release.

**What was proved, and by what.** The removal is proved by `tests/test_raw_bound.py`,
whose T1 and T2 build a payload over 400,000 characters and one pushed past the bound by
escaping alone, and which were seen to fail under a `[:400000]` mutation. A real run on a
copy of the database proved the complementary thing, which no unit test gives: on 35 real
boards the new writer stored 39 of 39 new postings as parseable JSON, byte-identical to
`json.dumps(parsed, ensure_ascii=False)`, left **0 of 19,142 pre-existing cells** changed
in length, and grew the column by exactly the 155,847 characters of the new rows.

**The pre-deploy census, taken read-only on production immediately before the release,
with its stop condition.** 19,018 postings, 97,630,178 characters of `raw`, largest cell
50,515; **0 cells at or over 200,000 characters, 0 that do not parse, 0 NULL**. The stop
condition was not met, so the release went ahead. That census cannot be taken again:
after this release nothing produces a cut cell, so it is the only evidence that none
existed.

**Deployed and verified**: image `32086b6cc61a`, the running container's image id equal to
it, `app.query` state `RUNNING`, `/health` `{"ok": true, "quick_check": "ok"}`, and the
patched line present inside the running container. The cron runner uses the same
`vedetta:local` tag, so the next scheduled run writes with the new writer. Rollback:
`vedetta:rollback-pre-d4-20261130T1057Z` and the ZFS snapshot
`tank/vedetta@pre-d4-20261130T1057Z`.

**Not yet done.** The post-release census, after the first scheduled run, is the only
production evidence that the new writer is correct, and it is still to be taken.

## 2026-11-30 — the eight operator decisions, and one figure measured instead of deduced

Recorded in the entries that were waiting for them: D3's decision 2 (`incomplete` stays
unset, decided by the evidence against the change), D10 (build the full per-posting
distinction), D11 (deferred to its own window), D15 (write the missing adapter), the
scheduled hour (moves to roughly 22:40 UTC, but not in the same run as a code release),
and the two about the 429 (measure whether the refusal is per address or per board, then
raise the signal in the digest).

One correction of this record, measured and not reasoned: the replica is production
through its **run 76** plus **two** runs triggered by hand there, so its numbering
collides with production's at 77, 78 and 79, and it is three days behind production rather
than one. The census figure the record carried for production after run 78 - 18,997
postings - was **right**, and was confirmed by production's own arithmetic.

A third concordant measurement, from a third hour of the day: from a different address all
35 sources answer `ok`, including the three boards that production has been refused by
with HTTP 429 for sixteen consecutive runs. The refusal is per address, not per board.
- 2026-12-07 — D4's task 17 closed by measurement: seven scheduled runs with the new
  writer of `posting.raw`, and a read-only census of production found zero NULL, zero
  empty, zero at the old 200,000 bound and zero unreadable across the 8,928 rows it
  touched. The defect it fixed stays latent - the largest stored advert is 50,515
  characters, a quarter of that bound - so the census shows no harm rather than a
  rescue. The scheduled-hour move was **not** made: re-measuring its premise first, as
  the plan required, found the premise gone - the throttled source had answered inside
  the 05:00 slot on three consecutive days. D10's second decision was built instead:
  a source that has gone ten runs or more without an `ok` is reported as SILENT, apart
  from the day's failures, in the digest, its subject line and the dashboard, under a
  word that names no cause because the rule counts runs and cannot see a cause. The
  threshold was measured at every value from 1 to 25. `close_missing` is untouched:
  silence is no evidence of a closure, and letting it close would have closed 581
  postings on none. See D16 in the improvements backlog.
- 2026-12-07 — An open posting no run has returned for a while now says so, and still
  counts. A read-only census of production found **8,668 open postings, 733 of which
  no run had seen for 24 or 38 runs**, from four employers - and nothing in the
  interface told them apart: the dashboard, the facets and the insights all filtered on
  `closed_run IS NULL` alone. The distribution turned out to be a cliff rather than a
  gradient: 7,935 postings under ten runs, nobody at all between ten and nineteen, then
  581 at exactly 24 and 152 at exactly 38. So D16's threshold of ten separates the four
  from everything else with fourteen runs to spare, and the rule reuses that constant
  rather than inventing a second one. Three things were added: a second figure beside
  the open count, a filter, and a tag on each posting carrying the number of runs.
  **Nothing was taken out of any total** - a posting that vanishes from a count is a
  hidden posting, and this project exists not to hide them. The measure is per posting
  and carries no diagnosis: refused, switched off, unverified, moved and quietly
  withdrawn all read alike from here, the same honesty as D16's SILENT section. Two
  findings worth more than the feature: the condition for a verified source also
  requires the **employer** to be enabled, so an employer that is disabled while
  holding open postings appears in neither the silent list nor the unwatched one, and
  this count is now the only place it shows; and a mutation that stayed **green**
  exposed that no test read the filter's own toggle link, so a toggle that could never
  switch itself off would have shipped unnoticed. Both are closed. See D19.
- 2026-12-07 — Per-source identification built (ADR-0019): **a capability, enabled on
  no source, and not deployed.** A source may name a profile in `identify_as`:
  `vedetta`, the default and unchanged; `browser-vedetta`, a current browser
  User-Agent with vedetta's own token appended; or `browser`, the bare browser string.
  Only the User-Agent changes. An unknown name is refused when the watchlist is saved
  and again when a poll starts, never read as the default. Every poll sent under a
  non-default profile records the profile and the exact string in its note, which the
  digest and a rebuilt digest print; the sources page names the profile, and the
  re-read command reports it. No request is added. It has **no measured beneficiary**:
  nothing in the record shows a different User-Agent opening any source, and the
  refusals with 429 are already measured as per address, where no change to what is
  sent can help. The README's "Requests identify themselves" and the FAQ's "It
  identifies itself honestly" now say that this is the default and that a profile is
  visible; the same FAQ sentence also lost two claims that were already false,
  conditional requests and one request per employer per day. The project still claims
  robots compliance for no source. Suite 714 to 768 passed, 4 skipped, 4 xfailed.

## 2026-12-07 — the Ashby adapter: a key the platform does not document, and a deploy that is inert by design

The fifth adapter. It serves the two employers that had no code to read them: the one
whose 152 postings have been frozen open since run 49, and one whose **only** source is
this platform and had never been polled. **Eightfold is now the last platform in the
database with no adapter**, one source; 38 of 39 sources are on a platform the code can
serve.

The decision that mattered was the posting key, and it was settled by reading the
platform's own demo board rather than its documentation — no watched employer was
queried. **A field `id` exists that the documentation does not list**: a UUID, the
first key of every posting, and the same UUID that appears in `jobUrl`. It is the only
identifier not derived from the title, so it is `platform_key`. Had the key been taken
from the title or the URL, every posting would have come back new on every run — a
duplicate in the database and old news in the digest, for ever. A posting that arrives
without it is skipped and counted, never emitted under an invented key; a board where
**no** posting has one is an error, because the field's disappearance would mean the
shape of the API changed and not that the board is empty.

Four more things the documentation gets wrong or omits, recorded in D15 for whoever
writes the next adapter for this platform: `jobUrl` carries the UUID and not a slug,
`compensation` is inside each posting and not at the top level, `postalAddress` also
carries `postalCode`, and **the documentation's own example JSON does not parse**.

The location is composed rather than copied, which is B2b applied at the adapter: the
platform's label plus the address's country when the label does not already name it,
compared whole-word — were the country ever written as a code, `"US"` is inside
`"Houston"`. The reasoning was checked in the code by an independent reviewer and then
measured over 720 label-and-country pairs: a verdict is the **best** of the fragments,
so adding one never lowers a verdict that already exists, and 95 pairs moved from no
verdict at all to `excluded`. The trap of this platform is that `addressRegion` can be
`"CA"` meaning California while the country is `"USA"`, and can also hold a country's
own name; measured, `"CA"` alone is judged *unknown* and is not taken for Canada.

**Deploying this changes nothing by itself, and that was measured rather than argued.**
In a container, against a copy of the real configuration and with no network, both new
sources sync as enabled with `verified_on` unset, so neither is polled until a human
confirms it; the same sync run with an image that lacks the adapter produces an
identical database, so registering it refuses nothing and strips nothing. The watchlist
validation that the adapter guide warns about — once an adapter exists, its sources are
checked against **its** declared parameters — passes on the real file.

What the first healthy poll will do, so it is not a surprise: `close_missing` decides
per **employer** and not per source, so the 152 postings close in that same run; there
is no avalanche of "new", because a source with no sightings is treated as seeding and
its postings are `seeded`; and the cross-route match needs the normalised title **and**
location to be identical. Measured read-only on production: **all 152** stored raw
locations already end in a recognised country, so the structural blocker is absent from
this employer's data. Whether the platform's own label text matches what the old route
stored is not knowable until that response arrives, which is exactly why `verified_on`
is a human step.

Three corrections of this record's own working, kept because each was caught by
somebody other than whoever made it. A first count of those 152 locations was computed
on the **normalised** column, where `normalise` has already stripped the punctuation,
so a classification that split on a comma was splitting on a character that no longer
existed; on the raw column the figure is 152 of 152 and not the 147 first reported. A
comment justifying the location decision claimed `"San Francisco"` is judged *unknown*;
it is judged *excluded*, because that city is in the inference table, and the example
was replaced with one that really is unknown. And a mutation proposed against
`"Austin, TX, Remote"` would have proved nothing for the same reason — Austin is in
that table too — so the test uses a label that genuinely carries no country.

Ten mutations in all were run against the tests, four of them written by the reviewer
after the first round and all four surviving it: the platform's own URL ignored, the
region dropped from the branch that has no label, the guard that keeps a malformed
entry from costing the whole board, and the country withheld from a label that already
has two commas. All four are red now. Suite 688 → **750 passed, 4 skipped, 4 xfailed**;
the adapter-contract tests went from 17 to 21 collected on their own, because they are
parametrized over the registry.

## 2026-12-07 — the Ashby adapter against the two real boards, and a correction of the entry above

The adapter was run against both real boards, which is the end-to-end check no fixture
can give. It works: **137 and 288 postings**, every key a distinct UUID, nothing without
text or a location, and **no notes at all** — so on these two boards no posting arrives
without an `id` and none is marked unlisted, which until now was unknown.

**The entry above bounded the wrong risk, and the real measurement reverses it.** It
said that because all 152 stored locations already end in a recognised country, the
structural blocker to the cross-route match was absent. True, and irrelevant: **not one
of the 152 matches — zero.** The platform composes `"Paris, France; Remote"` where the
old route stored `"Paris, France"`, and a multi-location posting carries up to ten
fragments; `normalise` keeps those words, so the two strings differ. Of the 152: 63
share a stored title but not its location, 82 stored titles are no longer on the board,
and 64 board titles were never stored. An independent reviewer had predicted this
outcome from a premise that was itself wrong — it assumed country-less stored locations,
which do not exist here — so the conclusion was right for a reason neither of us had.

**Then the consequence was measured too, and it is nil: none of the 152 carries a triage
decision or a triage event.** Zero. So the 63 recreated rows lose no recorded judgement,
and what the operator will see is 152 closures, 137 postings seeded without mail, and a
*possible duplicate* label on 63 of them pointing at a closed row — noise in the view,
nothing lost in the database. Had any been triaged, the honest move would have been to
carry the decisions across before switching the source on, and `vedetta dedupe` would
not have done it: that command folds postings stored twice by the language of their URL,
not postings migrated between platforms.

The lesson worth keeping is the order: measuring the mechanism produced an alarming
number, and measuring the consequence made it harmless. Stopping after the first would
have reported a cost that is not there; stopping before it would have missed that the
match fails completely.

Also settled, on the question of why one address is refused with HTTP 429 while another
is served: the NAS runs **no exit node** — the preference is unset and traffic to the
internet leaves through the LAN bridge with the NAS's own address — and no proxy is set.
So the comfortable explanation is ruled out, and what remains is the home connection's
own address.

## 2026-12-07 — why one address is refused: it is the pool, not the behaviour

The 429 question is settled as far as it can be from here, and the answer removes every
remedy that was on the table.

Already established in this record: the refusal is **per address**, because from a
different address all 35 sources answer `ok`, including the three boards this one has
been refused by for sixteen consecutive runs. Measured locally today: the machine runs
**no exit node** — the preference is unset and traffic to the internet leaves through
the LAN bridge with the machine's own address — and **no proxy** is configured. So
nothing in the path was rewriting the address.

Measured with three calls to neutral services, with a generic user agent and no
identifying data sent: the address belongs to a **consumer ISP's shared pool**, and the
CDN that issues the refusal confirms it sees that same address with no proxy in between.
The specific address, network and operator are deliberately **not written here**
(ADR-0013); they are in the operator's own notes.

**What follows, and it is the useful part.** A CDN scores reputation by range, and a
consumer pool is shared by a great many subscribers, so it carries its neighbourhood's
history regardless of how any one client behaves. Therefore **no behavioural remedy can
work**: not spacing the requests, not the backoff, not the user agent — none of them is
what is being judged. D10's two "honest remedies" were spacing the requests or accepting
the refusal; **spacing is now ruled out on evidence**, and accepting the refusal is what
is left from this line. D16 already reports those sources as silent rather than broken,
so the digest does not mislead while that is true.

The remaining alternatives are not code and not this record's to choose: a different
address from the operator's own provider, or a different line that the operator already
owns. Note for whoever reads this next: changing which line a request leaves from is not
the same thing as changing what the client says it is. When this entry was written the
project did not do the second at all. ADR-0019, built later the same day, lets a source
name a profile that sends a browser's User-Agent; it is enabled on no source, every poll
sent under one records the profile and the exact string, and it would not help here,
because these refusals are per address.

One weak datum, recorded as weak: a fourth service refused the query outright with HTTP
403 for a generic user agent. Measured again later the same day, it refused the
project's own user agent, three different `Accept` headers and a browser's user agent
alike, so what it refuses is not the client's identity. That makes this datum weak for
a different reason than the one first given here: it says nothing about the user
agent, and it is not counted as evidence — but it was the second refusal collected
from this address within ten minutes.

## 2026-12-08 — a loud boundary and a record-and-replay tool, instead of a translation layer: built, not deployed

The operator asked whether a layer should sit between what the sites and APIs give and
vedetta. The answer, recorded in ADR-0020, is no: `RawPosting` already is that layer, a
second one would express only the cheapest lines of each adapter, and what goes wrong
when a platform changes shape went wrong silently. What was built instead, in eight
commits on the branch `confine-rumoroso` (`0f4cb67` to `f9ab362`), **not deployed**:

- a capture seam: `vedetta run --record DIR` writes one capture per source and
  `vedetta replay DIR` runs the current adapters on them with no network and no database;
  captures hold real employer data, are kept outside the repository, and are ignored by
  `.gitignore`; a first round of fixes to replay itself before its first real run;
- contract tests over the adapter registry: a wrong answer raises, an empty listing stays
  empty, adapters import no database, an all-keyless response raises;
- Greenhouse and SmartRecruiters count a record without its key and raise when every
  record lacks it; the sitemap adapter counts the job pages it read and could not record,
  and raises when pages were read and nothing came back;
- a guard in the runner (`vedetta/boundary.py`): a poll whose keys collapse, or that
  places nothing, is an `error` (R1, R2); a poll whose keys all changed is recorded
  `partial` once (R3); a field that new postings stopped carrying is a note (R4);
  `vedetta replay DIR --guard` evaluates it on captures;
- the contract written into the `Adapter.fetch` docstring and `docs/adding-an-adapter.md`
  (rewritten, with every line reference re-read), and the residuals of each rule one by
  one in the backlog (D20 to D30).

**Two real measurements, both sending no request.** The record run of this day covered
35 sources, and replaying its 35 captures the same day gave 35 of 35 identical. After
all steps, the same 35 captures replay as 32 identical and 3 different, the three
sitemap sources that read pages yielding nothing; on all three only the notes differ and
the items are the same. The guard refused none and marked none. All four Workday sources
answered 429 on the record run, so the guard is unproven on real data for that
platform (D22).

Each rule was also measured on a read-only copy of production before it was built or
switched on: no stored key is empty or `"None"` among 716,072 sightings; none of 2,708
past polls had every key unknown; R4, simulated over 1,268 past polls, would have fired
on none, so its thresholds (5 and 1) come from the plan's rule and not from an edge in
the data.

The suite went from 857 passed, 4 skipped, 4 xfailed to **988 passed, 4 skipped,
4 xfailed**. Production code changed only in the adapters (with the new `capture.py`), the new
`boundary.py`, the runner (`poll`, and the recorder passed through `execute_in`) and the
command line. The next step is a second real run on a different day, whose
outcomes per source must match what `replay --guard` predicted.

## 2026-12-08 — Workday keeps the keyless rule too: built, not deployed

The review of the adapter documentation found that Workday still broke rule 4 of the
contract. An entry with no `externalPath`, no `bulletFields` and a title of `None` was
keyed `"None"`, one key shared by every such entry, so they merged into one posting - the
defect already removed from Greenhouse - and one with an empty title was skipped with no
count and no note. Both, and a title that is only whitespace (a key of spaces that the
runner's guard refuses, failing the whole poll), are now counted as Greenhouse,
SmartRecruiters and Ashby count them: skipped, one note for the poll, the listing marked
`incomplete` so nothing is closed on it, and an `AdapterError` when every entry of a
non-empty listing is keyless, judged over every page. Every key recorded before is
byte-for-byte unchanged: the path; else `str()` of the bullet fields; else the title,
unstripped. Rule 4 is now kept by all five adapters, and the all-keyless contract test
covers three of them. Not deployed.

## 2026-12-08 — the sources runbook, and the final real run on a fresh copy

`docs/sources-runbook.md` is the procedure for adding a source on a supported platform,
for reading a digest line, for repairing a source that broke, and for keeping a key that is
already recorded unchanged, written so that a person or a session that did not see this
work built can follow it. It links to `docs/adding-an-adapter.md` for what an adapter must
do instead of repeating it, and corrects one sentence there: syncing a watchlist never
removes a source from the database, so a shorter watchlist on a copy of the database does
not make a run poll one source.

The final real run, on a fresh copy of the data with the image built from `6f27035`: 35
sources polled, 31 `ok` and 4 errors. One error was a 404 on a single-request board, and
three were 429 on one platform; the fourth source of that platform answered, with 170
postings, every key a path, all already known, and no note. The guard refused none and
marked none; there was no keyless note and no field-drift note. The three sitemap sources
carried the unread-pages note, with 7, 14 and 4 pages. Replaying its 35 captures the same
day gave 35 of 35 identical. It was run on the same day as the record run, by the
operator's choice, where the plan had asked for a different day. Not deployed.

Two decisions of the operator, 2026-12-08, recorded where the text called them open. The
sitemap's unread pages stay a NOTE and do not become a FAILED, after two real runs gave
the same counts on the same three sources (7, 14 and 4 pages); the alternative and its
price stay in D26. The thresholds stay as calibrated (key-change floor 2; field-drift
history 5 and minimum 1), to be revisited if they prove noisy in production (D27, D28).
`AGENTS.md` at the repository root exists by the operator's choice of a tool-neutral
file. Two standing rules were added to it by the operator's decision of the same day:
history is never rewritten, and a human commits, pushes, merges, builds images and
deploys.

## 2026-12-08 — a refusal that is a bot challenge is called one: built, not deployed

Measured on the real captures of 2026-12-08, sending nothing: seven polls on one
platform were refused at their first request over two runs, and every one of those
answers was a 429 with no `Retry-After`, about 28.7 kB of `text/html`, `server:
cloudflare` and the response header `cf-mitigated: challenge`. That header is the CDN
saying it served a bot challenge - a refusal of the address or client, not a rate limit.
The record said only "refused with 429 and no Retry-After", which names the status and
hides what happened.

Now, when a refused response carries `cf-mitigated` (the name in any letter case; its
value quoted and, since it comes from the network, stripped of anything unprintable and of
surrounding spaces and capped at 40 characters; a value left empty counts as no header),
the note says the request was answered with a bot challenge and was therefore not asked
again, once however many requests it sums; and the poll's error reads `HTTP 429: a bot
challenge (response header cf-mitigated: "challenge") - a refusal of this address or
client, not a request to wait` instead of `HTTP 429`, in the four adapters that raise
`HTTP <status>` (a 403 challenge is named the same way). Without the header both texts are
what they were, byte for byte. No new outcome, column or retry rule: such a poll is
FAILED, and SILENT after ten runs, exactly as before. A capture of a challenged poll now
replays as `differs`, in its notes and error text only. Not deployed.

## 2026-12-08 — the living documents brought up to date with the code at c3482da

Documentation only. `docs/state.md` (five adapters, ADR-0019 and ADR-0020, capture and
replay, the boundary guard, the keyless rule, the runbook and AGENTS.md; production counts
kept with the date they were true, 2026-10-09), `docs/data-model.md` (the `partial` outcome,
`source_poll.note`, the `run` and `posting` columns added since, the closing rule as built,
and the code references that had drifted), the command list in `README.md`
(`backfill-text`, `reread-text`) and the headers of `docs/adding-an-adapter.md` and
`docs/sources-runbook.md`, whose references were re-checked. The code references in
`docs/adding-a-sector.md` were corrected, and its test counts re-measured. The source and employer counts
in `README.md` and `docs/state.md` disagree with each other and cannot be checked from
the repository; they are left for the operator.

## 2026-12-08 — a poll that left adverts unread is SHORT and closes nothing: built, not deployed

An adapter that reads an advert per new posting (Workday, SmartRecruiters, sitemap) stops
at the detail budget of 150 and leaves the rest for later polls. That poll used to be
`ok`, so `close_missing` could retire every recorded posting it had not seen, including
those whose advert was among the ones left: after a change of keys on a board larger than
the budget, most of the board on the second day, or on the first when one old key
survived (backlog D27). Decided by the operator on 2026-12-08: `Adapter.deferred()` now
sets `incomplete`, so such a poll is `partial`. The postings read are recorded, nothing
of that employer closes on that run, the digest shows SHORT with the deferral note -
which now also says that nothing of this employer was closed on this poll - and it clears
by itself on the first poll that defers nothing.

Measured read-only on a copy of production before building, on 2,949 polls: no poll on
record carries a deferral note, and the largest one-day intake of new postings on a
detail-reading source outside seeding was 131, 29 and 17 by platform, so on the record
the rule would never have fired. Detail-reading boards hold up to 1,409 postings today
and have held 2,730, so a drain after a change of keys lasts up to nine short days, and
up to eighteen at that size. A first reading (seeding) has no budget and never defers:
it is never short on this account.

Two consequences, decided the same day. **SILENT now counts runs with no `ok` and no
`partial`** (backlog D16): a short answer is an answer, so nine short days and then an
error print FAILED, not SILENT; an `empty` poll still counts toward silence. The digest
and the dashboard now say "no ok or short poll for N runs in a row". And **a sitemap
source with more than 150 matched pages that never become postings is SHORT on every
poll**, with a deferral count that does not fall, and closes nothing: accepted as the
visible signal that `job_url_pattern` matches pages that are not postings (backlog D26;
the measured counts are 7, 14 and 4). No new outcome, column or schema. A capture of a
poll that deferred anything now replays as `differs` in `incomplete` and in its note.

Found in review and fixed in the same change: a poll that returned no items was recorded
`empty` before `incomplete` was read, and `empty` does not stop closures when a sibling
route of the employer answers `ok`. A Workday board declaring 2 postings and serving
none - its note saying nothing is closed from this poll - would have let the sibling
close its postings; so would an Ashby board whose entries are all keyless or unlisted.
`incomplete` is now read first: such a poll is SHORT with 0 postings and closes nothing,
and a plain empty answer is EMPTY and closes as before. The interface's run page says
"Answered short" for a `partial` poll, where it said "Short listing". Not deployed.

## 2026-12-08 — an Eightfold adapter: built, not deployed, not yet run against the real board

`vedetta/adapters/eightfold.py`, registered with one import and one entry: the last
platform in the database with no adapter. Built from one set of read-only measurements;
it has never been run against the board, and the one source on that platform stays
unpolled until the operator adds its `domain` and, after a trial on a copy, sets
`verified_on` (`adding-an-adapter.md`, "If the platform is `eightfold`").

Shaped as the Workday adapter, by the operator's decision of 2026-12-08: the whole
listing on every poll, ten positions a page with 1.5 s between requests (the pace
measured, nothing faster tried); a posting already recorded re-sighted from the listing
alone; one detail per new posting within the detail budget, the rest deferred and the
poll SHORT; a first reading with no budget. The key is `str(id)`, never the
requisition number. An envelope that says failure inside an HTTP 200 is an error.

The listing is walked anchored on ids, decided by the operator the same day after a
measurement: the board serves two views of its list, alternating between requests, one
with a few more postings at the top, so a walk by offsets would lose postings each time
the answers went from the richer to the poorer view, and a rule built first - SHORT
whenever `count` moved - would have fired on every poll. Each page now starts two
before the furthest point read, measured in the poorest recent view; a page whose
first keyed entry was not already read is asked again from earlier, and one that still
cannot be joined is said and makes the poll SHORT. Tested as a property against
stand-ins with two views on every rhythm and with postings added and removed mid-walk:
every posting on every view answered is collected, or the poll is SHORT. About 260
listing requests at the measured size when the views agree, about 350 when they
alternate at random. The total is compared with the smallest `count` seen. Found in
review and fixed the same day: a run of eight positions without an id held the walk
until its cap; a `count` smaller than the board ended the walk early as `ok`; and a
posting only the richer view holds was read only if that view answered start 0 - the
top is now asked again at the end, and a poll that cannot read it with a posting on
record unseen is SHORT. A third review the same day: the top is asked again up to eight
times, not three; a posting without an id only the fuller view's top holds is counted,
so the poll is SHORT; and each position without an id is counted once however many
overlapping pages read it, the number bounded by what the board holds beside the keyed
postings read - exact on one view, never below the positions read.

One change outside the adapter: `retrying` asks **once** more, after a pause, after a
429 that carries neither `Retry-After` nor `cf-mitigated`, for an adapter that sets
`ask_again_after_bare_429` - only this one, because the board answers the first request
of a connection exactly that way and with 200 a few seconds later. Every other adapter is
unchanged, proven per adapter; a second such 429 is a refusal with the refusal note, and
a challenged 429 is never asked again. That first refusal is expected and, the first time
in a poll the re-ask is answered 200, leaves no note (operator's decision of 2026-12-08;
a second is said); any other retry is noted as before. The whole poll is one client, so the session cookie the board
sets is kept: a poll costs one refusal. What it leaves open is backlog D31, the run lock
first among it: a first reading of the measured board outlasts the lock's 30 minutes.
Suite 1028 to 1188 passed, 4 skipped, 4 xfailed. Not deployed.

## 2026-12-09 — the run lock lasts a long run: built, not deployed

The run lock was presumed stale 30 minutes after it was taken and was never refreshed,
while a first reading of a large board lasts over an hour: a second run started in that
time took the lock over and polled every source alongside the first, and the first,
ending, deleted the lock the second held. The lock is now judged by its last refresh,
and every request a run sends refreshes it, at most once a minute against the 30
minutes. The holder is known by a random token; every write of the lock is whole; of
two runs taking over one stale lock exactly one wins. A run that finds its lock taken
over - possible only after 30 minutes without a single request - stops at its next
request, is marked failed with the reason, sends no digest, and exits 4 (operator's
decision pending: stopping is the conservative choice; the postings it recorded are in
the interface but in no email). Its release, like every release, removes only its own
lock. A lock written by the version before is judged by its start, as before; deploy
both images while no run is in progress, because a run of the old version still
deletes whatever lock is there when it ends (now in the runbook, section 3.1). After
review: a contender that died after claiming a take-over no longer blocks every later
start - its marker is swept before anyone judges, once older than the stale window, so
it costs at most 30 minutes of refused starts; a release reads the lock before moving
it aside, so a lock already taken over is never away for a third run to slip in; a
holder silent past the window that finds the lock gone stops instead of putting it
back; relabel and backfill-text refresh it per posting and exit 4 if it is lost;
`vedetta run` names the stopped run and the command that queues its postings,
`vedetta digest --run N`. Backlog D31, first bullet, closed.
Suite 1188 to 1223 passed, 4 skipped, 4 xfailed. Not deployed.

## 2026-12-09 — the Eightfold adapter's first trial against the real board: nothing deployed

The adapter was run for the first time against the board it was written for, on a trial
root in Docker - a copy of the data, the image built from b3c3bfe, `--stdout` and
`--record`. Nothing in production was touched and nothing is deployed.

The first reading, a seeding poll with no detail budget: 80 minutes, `ok`, no note, no
error. 2,120 postings read, every one with title, place, date and address; 2,025
postings created, the other 95 joined to a posting of the same title and place by
reconcile's ordinary rule; 0 closed. 267 listing requests: one refused with the bare
429 and asked again - the only refusal of the whole poll, so one client and its cookie
held for 80 minutes, and, as decided, not reported. 2,120 detail requests: 2,118
answered 200, 2 answered 404 (postings probably gone between listing and detail, kept with their
listing text). Every key 16 digits. The walk: 262 steps of 8 and 3 of 5, no page left
unlinked, the last page 9 long. The capture, 38 MB in one file, replayed offline in a
container with no network: identical, the guard refusing none and marking none.

The second poll, started right after: 8.9 minutes, `ok`, no note. 2,121 postings: 2,115
re-sighted from the listing alone and 6 new ones read with 6 detail requests; 5
created (one joined), 5 closed; 267 listing requests, one refusal as before; capture
3.2 MB. Each of the 5 closures was checked: its two neighbours in the first poll's
listing are adjacent in a page of the second's, so the listing as served no longer held
it; asked directly, 4 answer 404 and 1 still answers 200 - a posting taken off the
listing whose page is still served. On this platform a detail answering 200 is not
evidence that a posting is still listed.

A correction to what the documents said of the board's two views. In the first reading
15 of 266 answers carried a `count` 3 higher than the rest: the first 12, one more, and
two near the 180th. Their pages matched the others' at the top and were shifted by 3
deep in the list, so the 3 extra postings sat in the middle of it, not at its top, and
the lower count was the later state: 3 postings taken down early in the
walk, some answers served for minutes afterwards from a copy that still held them. The
measurement of 2026-12-08, a view 4 longer at the top, was the same thing for postings
added. The board's answers lag minutes behind any change, an addition at the top or a
removal anywhere; "the views differ only at their tops" is not what the board does.
The walk held: it collected exactly the later state, linked every page, and neither
missed nor invented a posting. Driven through the real walk with the measured shape -
2,120 postings, 3 more in a stale copy at any place from 130 to 1,410, the measured
rhythm of stale answers - it gives the same: `ok`, 266 listing answers, exactly the
current list. What each kind of lag can cost an `ok` poll is now a table in
`adding-an-adapter.md`: in none does it miss a posting still open that was listed before the change; it can keep a posting
taken down for a day, or leave a new one for the next poll. One consequence is left
open, backlog D31: the re-read of the top can be spent on a stale answer and make a poll
SHORT for nothing, its closures a day late; unmeasured, neither poll hit it. Rate of
change: 6 added and 5 taken down in about 90 minutes between the polls, 3 taken down
early in the first walk.

Documents: the guide's Eightfold section (the trial, the operator's remaining
steps - `domain`, then `verified_on`, in production - the measured cost, the walk's
reliance and the table), backlog D31, the runbook's two Eightfold rows, `state.md`. The
adapter's comments brought in line with the trial; no behaviour changed.
Suite 1223 passed, 4 skipped, 4 xfailed, unchanged.

## 2026-12-09 — deployed: D19, D15 with per-source identification, and the adapter boundary branch

Deployed on 2026-12-09 between 02:13 and 02:28 UTC, in three stages, each with the
suite run inside the new image before the interface was recreated: D19 (`4b42bfb`, 730
passed), D15 with per-source identification, ADR-0019 (`76e1f10`, 861 passed),
then the adapter boundary branch (`c18f2bf`, 1226 passed, 1 skipped, 4 xfailed). No
schema change. A snapshot and the previous image were kept before each stage.

The new run lock's file operations - hard link, atomic replace, exclusive create - were
checked on the production volume, in a scratch folder, with the production image under
the runner's restrictions: all behave; a second holder is refused, and nothing is left
after release.

The first scheduled run on the new code, run 90 at 05:00 UTC on 2026-12-09, finished
cleanly in 2 minutes and its digest was delivered: 30 polls ok, 5 errors - the source
whose board vanished with a 404, and the four Workday sources refused by a bot
challenge, as in run 89 - 177 postings created, 231 closed, and no lock left behind.

The watchlist entries waiting on these adapters were applied on 2026-12-09, after a
rehearsal on a copy: the two Ashby sources' `verified_on`, the Eightfold source's
`domain` and `verified_on`, and the vanished board disabled with its successor added.
The first run with the Eightfold source makes its first reading, expected to take about 80 minutes, as on the trial.

The final check ADR-0020 asked for is done: the captures of 2026-12-08, replayed with the
deployed code under the guard, predicted run 90's outcome for 34 of its 35 sources. The
35th is a Workday source that answers some polls and refuses others with a bot challenge:
refused in run 89, it answered the capture taken later on 2026-12-08 and refused run 90; a
capture of it at 02:31 UTC on 2026-12-09 holds the same refusal.

Earlier entries that say "built, not deployed" are left as they were written; the
living documents (`state.md`, the backlog's status markers, ADR-0019 and ADR-0020, the
Eightfold section of `adding-an-adapter.md`, the README) now say deployed 2026-12-09.

## 2026-12-10 — `/health` answers at once, and says how old its integrity check is: built, not deployed

Measured on production on 2026-12-10, read-only. `/health` ran `PRAGMA quick_check` over
the whole database on every request: 4.04 s on a file of 428 MB (387 MB the day before;
a first reading had added about 2,600 postings), while the object count beside it took
0.00 s. Five calls took 6.2, 5.8, 4.09, 4.09 and 4.07 s. The container's own probe,
every 30 s with a 4 s limit, had failed 295 times in a row, so the container was marked
unhealthy while the interface worked and `/health` said ok; the host's probe, every 5
minutes with an 8 s limit, had single failures, before the deploy too. The file grows
every day, and every 30 s the whole of it was read for a probe.

Now (`vedetta/web/health.py`): the file's existence and size and the object count are
checked on every request, the outbox as before; the full integrity check runs at most
once per 15 minutes (`REUSE_FOR`) per database and its result is reused, with its age
in a new key, `quick_check_age_s`. Past the window, the probe that notices starts one
refresh in the background and answers with the previous result at once. At most one
check runs at a time: a probe arriving meanwhile gets the previous result without
waiting. A failed check, or one that raised, is never reused - it is not ok at once and
the next probe checks again - and a result not refreshed for an hour (`STALE_LIMIT`)
while its refresh is still running - one that hangs - is not ok, with a reason that says
the integrity check is stale; with none running, the probe checks again. The first
request after the interface starts runs the check and waits for it: about 4 s at today's
size, inside the host's 8 s limit, so a deploy raises no alarm and no `ok` is ever one
nobody checked. With the file not yet in memory that first check is slower - 14 s on a
trial machine for a file of this size - and the probe that waits for it can fail once;
the check still finishes and the next probe is answered from it, and the host alerts
only after two failures in a row. The keys `ok`, `objects`, `quick_check` and
`outbox`, and the 200/503 status, mean what they did. A file that is not a database now
answers 503 with the reason `unreadable: ...`, where `db.check` raised and the route
answered 500. `vedetta check` on the command line is unchanged: `db.check`, whole, every
time. Suite 1223 to 1240 passed, 4 skipped, 4 xfailed. Not deployed.

## 2026-12-10 — `/health` opens nothing on the database file: built, not deployed

The previous entry's change was deployed on 2026-12-10 between 10:26 and 10:31 UTC.
Measured after it: six calls to `/health` took 0.05 s each; the container's own probe
was healthy with 0 failing; a background refresh was seen at 15 minutes, the answer's
age going from 893 s to 10 s.

But roughly one `/health` in sixty still took 2 to 5 s. Found read-only or on a copy:

1. Inside the interface's container the slow part was only the per-request object
   count, `SELECT count(*) FROM sqlite_master` on a read-only connection: up to 4.99 s,
   about once every 10 s of repeated calls. Loading the configuration, the `stat`, the
   outbox listing: never. The time is spent in the first query; the connect itself
   returns at once.
2. On a coherent copy on the same file system, in a separate container with nothing
   else touching the file: the same, 4 of 133 opens, 5.07 s. A lower `timeout=` on the
   connection changes nothing (4 of 136, 4.98 s). On the trial machine's Docker volume,
   another file system: 0 of 232.
3. Without SQLite at all - a plain file opened, truncated to 3 bytes, extended, mapped,
   written through the map and closed, in a loop - `ftruncate` stalls 5.02 s, 4 of 118.
   Extending, writing and closing never do.
4. With one read-only connection held open for the whole loop: 0 of 233.
5. Read-only and read-write opens alternated: the read-write ones stall too (2 of 101,
   4.78 s). One read-only open every 10 s followed by dense read-write opens: 0 of 265.
6. Holding a read-only connection open has a price: a writer that closes while it is
   held leaves its WAL in place, not checkpointed (20,632 bytes after a one-row write),
   and closing the held connection does not clear it either; a writer that closes last
   removes both `-wal` and `-shm`.

An inference, not measured: the first connection to a WAL database truncates its `-shm`
file, and on this file system a truncate of a file recently written through a mapping
can wait for the next periodic flush, whose default interval there is 5 s.

The first design kept a cheap check of the file's contents on every request: its first
16 bytes, SQLite's header, read with a plain `open`. Review found it unsafe before
anything was built. POSIX locks belong to the process, not to the descriptor: closing
any descriptor on the file releases every lock the process holds on it, including those
of the SQLite connections the interface's other threads have open, and SQLite's own
documentation lists this among the ways to corrupt a database. Measured on Linux with
SQLite 3.46.1, the version in production: with one connection holding a WAL database, a
writer in another process that inserts a row and closes leaves the `-wal` in place; after
one plain open and close of the file in the holding process, the writer removes the
`-wal` while that connection still holds the database - twice each way. On Windows the
same steps change nothing, so the suite run there cannot see it.

Now (`vedetta/web/health.py`): the request path opens nothing on the database file -
no SQLite connection and no descriptor. Each request reads only the file's `stat`: it
exists, it is not empty, and it is the same file, the same device and inode, as the one
the reused result was taken from. The object count moved into the reused check, on the
check's own read-only connection, beside `PRAGMA quick_check`; SQLite reads the header
there, so a file that is not a database makes the check raise. So `objects` is now as
old as `quick_check_age_s`. A check that counted no objects is not ok and never reused,
as a failed one; a different file at the same path - a restore that renames a new file
into place, say - is a first request: the probe checks it and waits. A file deleted and
created again can receive the inode number just freed - file systems can reuse one,
whether production's does was not measured - and is then taken for the same file and
caught by the next check instead. The answers say what they said: `missing or empty`
for a missing or empty file; `unreadable: DatabaseError: file is not a database` for a
file that is not one, the wording of before, now from the check; `the integrity check
raised ...` when `quick_check` itself raises. The module's docstring says why nothing
there may ever open the file with a plain `open`. The keys and the 200/503 status are
unchanged; `db.check`, `vedetta check` and `app.py` are untouched.

Measured on 2026-12-10 after it was built, on the coherent copy on the production file
system, in two separate containers with nothing else touching the file, 60 s of
`health.status` calls 0.15 s apart. The deployed code: 209 calls after the first, 7
over 0.3 s, the slowest 5.07 s, 209 connections opened after the first call. This
change: 400 calls after the first, none over 0.3 s, the slowest under a millisecond, no
connection opened after the first call. In both the first call ran the whole check in
about 4 s, and every answer was ok.

Not chosen: a read-only connection held open for the interface's life. It removes the
stall (measure 4), but it stops every writer's checkpoint on close while the interface
runs (measure 6), and it keeps a descriptor on a file that may be replaced.

What this gives up: a file overwritten in place, keeping its inode, with something that
is not a sound database, is caught by the next check, up to 15 minutes later - the window
every other corruption already had; an emptied or deleted file is still caught on every
request. What can still meet the stall: the check itself, every 15 minutes in the
background; the first request after a start; `vedetta check`; every probe while the last
check failed, since a failure is never reused; and a page whose read-write open follows
that 15-minutely read-only one. Before, every probe could (D34). Suite 1240 to 1246
passed, 4 skipped, 4 xfailed. Not deployed.

## 2026-12-10 — deployed: `/health` reuses its integrity check, then opens nothing on the database file

The reused integrity check (the entry "`/health` answers at once, and says how old its
integrity check is") was merged and deployed on 2026-12-10 between 10:26 and 10:31 UTC.
What was measured after that deploy is in the entry "`/health` opens nothing on the
database file", which it led to.

"`/health` opens nothing on the database file" was merged as `53a015a` and deployed on
2026-12-10 between 12:18 and 12:22 UTC, by the same staged procedure as the deployment
of 2026-12-09: a file system snapshot and a rollback image taken first; the suite run
inside the new image, 1249 passed, 1 skipped, 4 xfailed (the image runs three tests the
PC skips); the interface recreated on the new image; `/health` ok; `vedetta check` ok.

Measured after it, in production, read-only: 400 calls to `/health` 0.25 s apart over
two minutes, none over 0.3 s, the slowest 0.08 s, every answer ok, and the container's
probe healthy with 0 failing. Around the next background refresh, 240 calls 0.25 s
apart: none over 0.3 s, the slowest 0.10 s, the check's age going from 884 s to 55 s at
the end of the window - the refresh ran - and the probe healthy with 0 failing. The same
window before this change, measured the same way on the same day: 4 of 240 over 0.3 s,
the slowest 5.13 s.

Still open, unchanged by the deploy: D32's first point, a check that hangs blocking every
probe that waits for it, and D34, an open of the database that can still stall for
about 5 s - no longer on every probe, but in the places that entry lists.

Earlier entries that say "built, not deployed" are left as they were written; the
living documents (`state.md` and the backlog's status markers) now say deployed
2026-12-10.

## 2026-12-10 — D33, an interface through which agents operate Vedetta: designed, not built

A council designed D33 on 2026-12-10: two plans, an attack on each, an arbitration that
fixed one of them with fifteen decisions, the operator's answers to the nine questions the
arbiter left open, and a final plan that passed review. **Nothing is built; the work stops
at the plan.** The outcome is recorded in the backlog's D33.

The form chosen is a versioned JSON command group, `vedetta api v1 <verb>`, inside the
application's image, reached only through a gate on the host run as the forced command of
an SSH key, one per agent. Agents read freely and try anything on a copy in which
production is not mounted; real actions are proposed as a frozen, hashed command and run
only when a person confirms them in a terminal on the host. Routes in the web interface
were rejected: it has no authentication and its actions work for whoever reaches it
(`vedetta/web/app.py:399-425`, `487-500`, `335-376`), and a deploy recreates it.

One decision is the operator's against the arbiter's: networked trials on a copy are free
for any address, within caps, with no exclusion of private addresses. The price, as the
arbiter stated it: an agent can make the host fetch addresses it chose, the home network
included, and a free trial bypasses the rule that enrolling a source is a human act; the
caps and the record of every call bound it.

The first entry criterion is that a forced-command key and a per-account sudo rule survive
an upgrade of the host's operating system. It was read on the host on 2026-12-10,
read-only, and against the host system's documentation, and is provisional until an
actual upgrade is observed. The account's SSH keys and sudo rules are fields of the host's
own account configuration, and the keys file on disk matched them exactly (measured); the
home directory and the system configuration directory both live in the part of the system
an upgrade replaces (measured), so what survives is what that configuration regenerates,
not what is written by hand (inferred from the two measurements). A per-account sudo rule
limited to named commands is a supported setting of it (documented), so it is expected to
survive; a hand-written sudo file is not (documented, and in users' reports). Whether a
forced-command option on a key is accepted and kept is **not established**: no key on the
host carried options on 2026-12-10 (measured), and the documentation does not say; it
needs a trial on the host by the person, then an observed upgrade. Until then the
criterion is open, and if it fails the form has to be planned again. Ten points stay
open, each to be decided at the step that depends on it. The plan is working material
and is kept outside the repository; its first step writes the public contract, an ADR
and a document of the interface. No code, test or deployment changed.

## 2026-12-20 — an Eightfold poll stores how its walk went, and never mails it: built, not deployed

A scheduled run records nothing per request, so a poll that came back `ok` in 448 s on
2026-12-20 could not be explained afterwards: how many listing answers it used, whether
the board's `count` changed during the walk, where the time went. Every Eightfold poll,
failed ones included, now leaves `adapter.trace`, one line apart from its notes, and the
runner stores it at the end of `source_poll.note`: `walk: 3 listing pages read in 3 s |
counts 25 x3 | 0 retry waits, 0 s | 25 adverts read in 31 s`. It gives the pages split
at a restart, the declared counts in order run-length encoded (at most 8 runs per walk),
the waits before a retry, summed from what was asked of `sleep`, and the seconds of the
listing and of the adverts read after it. It states only what was counted: a switch met
in the last answers of a walk is not named, and the last run shows as it was. The
operator chose to keep it out of the email, as with the first 429 of each poll
(2026-12-08): what `poll` returns, what the digest prints live or rebuilt, and the run's
progress lines carry the note without it. One helper pair in `adapters/base.py`,
`with_trace` and `split_trace`, joins and parts the two. A part counts as a trace only
when it matches the trace's whole grammar, so a note cannot lose a sentence to it. The
dashboard and the agent interface show the stored note, trace included. `retrying`
tells an adapter of each wait through a hook that does nothing by default, and the
outcome, the items, closures, requests and pacing are unchanged. No schema change. One
test helper changed, because the stored note is no longer the returned note. Suite 1730
to 1744 passed, 4 skipped, 4 xfailed. Not deployed.

## 2026-12-21 — a finished run's elapsed time comes from its two stamps: built, not deployed

`progress.snapshot` worked out a finished run's duration as the age of `started_at`
minus the age of `finished_at`, reading the clock twice. The result moved by the time
between the two reads, so a five-second run could read 4 s, and when both reads fell
in the same microsecond the zero was taken for "no value" and the run page dropped
"0s elapsed". It is now `finished_at - started_at`, with no clock, and zero reads as
0 seconds. A running run still counts from the clock. Unparseable stamps behave as
before. The run page's heading had the same test of the zero, so a 0-second run read
"Finished." beside "0s elapsed": it now reads "Finished in 0 seconds.", and a 1-second
run "Finished in 1 second." rather than "1 seconds". No schema change. Suite 1745 to
1750 passed, 4 skipped, 4 xfailed. Not deployed.

## 2026-12-21 — the optional AI review, off by default: built, not deployed

ADR-0018's review is in the code: `vedetta/review/` (settings, verdict, prompt,
providers, store, worker), the command `vedetta ai-review`, a page of its own at
`/ai-review`, and three tables. A model marks each of the reader's criteria against one
posting's advert and quotes the advert for each mark; the program adds the marks up by
the rule written in full in ADR-0018 (G6) and shows its working. The digest, the
postings page, the facets, the labels, the triage and `workable` are untouched. Nothing
here is validated against the reader's own decisions, and the two hosted dialects are
exercised against mocks only (ADR-0018, A6). **Nothing is deployed.**

**Off by default, and what off means** (ADR-0018, A7). The review is on only when
`config/review.yaml` exists and says `enabled: true`. Whether the file exists is asked
with a `stat`, before anything of `vedetta.review` is imported; the shipped
`config/review.example.yaml` is never read in its place. With the review off there is
no thread, no connection, no new file and no new write; the navigation link, the
dashboard line and the Configuration tab are absent, and `/config/review`,
`/ai-review` and its three buttons each answer Flask's plain 404, sent before any
database open. They appear only
when the file exists and is either enabled or has problems to report. `/health` gains
nothing from the review and still opens nothing on the database file, so no probe
watches the review:
a failing worker shows on the dashboard line, on the review page and in the
interface's log. Switching the review on is done on the host, by creating
`config/review.yaml` from the example, and takes effect when the interface is
restarted.

**The page.** Every open workable posting appears on it exactly once, whatever its score
(G4), and one not reviewed, or whose review failed, is never shown as not recommended
(G5). "Queue 25 older" queues the newest 25 postings nobody has asked about; "Clear
queue" cancels what has not started, and keeps the rows with the outcome `cancelled`
rather than deleting them. A posting is retired after three failures since its latest
`ok` review (A2); "Try again", beside a retired posting whose current text has no `ok`
review and which has nothing queued or running, opens one row for it, which buys at
most one attempt (A8). It is refused, with the reason on the page, when the
posting is not retired, already has a queued or running row, is no longer open and
workable, or already has an `ok` review of its current text; and while
`config/review.yaml` has problems, as Queue is.

**The command.** `vedetta ai-review` alone is a report and sends nothing.
`--probe` sends one fixed request, with no advert and none of the reader's brief or
criteria, and writes no row;
`--show ID` prints the exact request for one posting and sends nothing;
`--queue N`, `--unqueue` and `--retry POSTING_ID` are previews unless `--apply` is given;
`--drain --limit N` works the queue, then unasked postings, up to N, in the foreground. `--queue` and `--retry`, previews
included, are refused with exit 1 while the review is off or its file has problems.
`--unqueue --apply` is allowed whatever the configuration says, so rows queued before
the review was switched off can still be cleared. No form creates the database: with
none, every form but `--probe` exits 1 and creates nothing. Everything of the review is
imported inside the command's own function, so `vedetta run` completes in a process
where `vedetta.review` cannot be imported at all.

**The worker.** `vedetta-web` starts the review's thread at start-up only if, at that
moment, `config/review.yaml` exists, can be used and is enabled. Each cycle reads the
file before it opens any connection, and opens none while the database file does not
exist. A cycle that finds the review switched off lets the attempt in flight finish and
close its own row - a call already sent cannot be recalled, and what it cost is spent -
then closes the connection and returns, writing nothing further. Switching the review
on again, or repairing a file that could not be used, takes a restart; until then the
page and the dashboard line say that no worker is running. A foreground
`--drain --limit N` reads the file once, when it starts, so switching the review off
does not stop one already running.

**What it can spend.** `limits.daily` bounds the automatic path only: the attempts the
thread starts on its own that reached a model on that UTC day. Queue (the page's
button and `--queue N --apply`), Try again (and `--retry ID --apply`),
`--drain --limit N` and `--probe` are outside it - a person's queued rows are worked
even when the day's automatic budget is spent, and a probe writes no row, so no count
shows it. So the daily cap is not a bound on what the review spends (ADR-0018, A7 and
A8). The interface has no login, and who may spend is not decided: that is decided when
the review is first switched on, and until then switching it on exposes the spend to
whoever can reach the interface (backlog D39).

**The schema.** The three tables `ai_review`, `ai_state` and `ai_input` are in
`db.SCHEMA`, so they exist, empty, on every installation, whether or not the review is
ever switched on: new tables, so `CREATE TABLE IF NOT EXISTS` creates them on an
existing database at its next connection, with no entry in `MIGRATIONS`. With them come
an index, two automatic indexes and two triggers, eight objects in all: the object count
`/health` reports on a fresh database goes from 34 to 42, and so does the one
`vedetta api v1 check` reports.

**The agent interface never exposes `review.yaml`**, enabled or not: `config review` and
`config-check review` are a `bad_request`, as is any name outside the four files of the
contract (`docs/agent-interface.md`, section 6), although the web interface's editor
serves it.

**The write boundary** (G2). The review writes only through `vedetta/review/store.py`,
whose connection carries a SQLite authorizer that refuses a write to any table but its
three, every DDL statement, ATTACH and every PRAGMA that assigns. It also refuses a
DELETE of an `ai_review` row, and an UPDATE of its id under any of its names: `id`, and
the rowid aliases `rowid`, `_rowid_` and `oid`, which the authorizer reports as
`ROWID`. Refusing `id` alone left `UPDATE OR REPLACE ai_review SET rowid = <a finished
id>` on an open row deleting the finished attempt in silence; that alias is now closed,
with tests. Two triggers in the schema hold through any connection: a finished attempt
is never rewritten, and never replaced by an `INSERT OR REPLACE`. One way through
remains, outside the review's own connection (backlog D40).

**The network block's `loopback` marker.** `tests/conftest.py` blocks the network for
the whole session. A test marked `@pytest.mark.loopback` may, during its own call, reach
numeric `127.0.0.1` and nothing else, for a real server it starts there itself; some of
the review's provider tests need one, to prove what a mock transport bypasses. The
harness's own tests cover the exemption.

Known limits, written down rather than fixed: backlog D37 to D44.

## 2026-12-22 — real employer names removed from the current tree: nothing deployed

The repository is public, and its current tree no longer names real employers: not in
the shipped examples, the tests, the comments in the code or the documentation. Earlier
entries of this changelog and of `docs/improvements-backlog.md` were edited in place,
against this file's own append-only rule, to use invented names (`Example Alder` and
the like) or a neutral description; their figures and dates are unchanged. The history
is not rewritten: earlier commits keep the names they had. ADR-0013 is amended: the
shipped example watchlist names invented employers whose boards do not exist, so a run
against it lists their sources as `FAILED` and sends no email. No code path changed;
the suite still counts 2551 passed.

## 2026-12-22 — a failed first poll is not seeding, and its run is mailed: built, not deployed

A run sends no digest when every source was seeding, so a first reading is not mailed as
news. That was decided before the polls, from whether each source had a sighting on
record, so a source whose first poll failed counted as seeded. A new installation whose
every first poll failed (a wrong identifier, a board that does not exist) then sent
nothing on every run: `vedetta run` printed "(every source was seeded on this run:
nothing sent, by design)", for as long as the polls kept failing, because a failed poll
records nothing and the source stays seeding. Under the scheduler nobody was told.
Whether the digest is sent is now decided after the polls (`run._execute_in`): it is
withheld only when every source was seeding and recorded at least one posting on the
run. A first poll that failed, or answered with nothing (`empty`, or SHORT with no item),
seeded nothing, so the digest goes out, with the failure under SOURCE HEALTH. A run on
which some sources seed and others fail is sent, and the postings of the ones that seeded
are still reported as seeded, not as news. A run on which every source seeded stays
silent, as before. `vedetta run --seed` follows the same rule: everything it first sees is
recorded as history, and its digest still goes out if a source fails or records nothing;
its help says so. Per source nothing changed: a source with no sighting is still seeding,
so its first poll that answers is still recorded silently.

A run against the shipped example watchlist is therefore mailed, with each source it polls
under SOURCE HEALTH as `FAILED`: the example boards do not exist, so no first poll seeds
anything. This replaces "sends no email" in the entry above and in ADR-0013's amendment;
the entry above is left as written, and the amendment's sentence is rewritten in place.

`run.seeding` keeps its meaning and is written once, before the polls, as before: 1 when
every source was seeding when the run started. It is what `vedetta digest --list`, the
API's `runs` and `vedetta digest --run N` read, and it is what they need: every posting
first seen on such a run came from a seeding source, so a run of that kind that was never
dispatched (`vedetta run --stdout`) is still filed as "seeded, by design" and rebuilt with
its postings under seeded. A run that was dispatched is filed as sent or queued, which
comes first. `run.py` docstring, `dispatch.py` docstring, the `--seed` help, the README,
the sources runbook, `data-model.md`, `prompt.md` and an amendment to ADR-0008 say so; the
line citations of `run.py` in the guides and the backlog moved with the code. No schema
change. Known limits: backlog D45; the first two are older than this change, the third
came with it. Suite 2551 to 2562 passed, 5 skipped, 4 xfailed. Not deployed.

## 2026-12-22 — deployed: seven changes between 2026-12-18 and 2026-12-22, ending at `f1b26ad`, with the optional AI review switched off

Since the deployment of 2026-12-10, seven more were made, each by the same staged
procedure as that one: a file system snapshot and a rollback image taken first; the
suite run inside the new image; the interface recreated on the new image; `/health` ok;
and `vedetta check`, read-only, as the last step - its result is given below where it
was written down. Each moved production forward from the merge deployed before it. Times
are UTC. Only the sixth changed the schema.

1. **2026-12-18, 08:09 to 08:14, `bc8dd54`** (pull request 10): the three Eightfold
   changes recorded in backlog D31 - closed postings no longer counted as unseen by the
   top's check (`run.open_keys`), a walk that meets a snapshot switch read again from
   the top (`SWITCH_RUN`, 16 answers), and a pause of 1.0 s before every request
   instead of 1.5 s. Suite inside the new image: 1281 passed. `/health` ok; `vedetta
   check`, read-only, ok, 37 objects; the deployed code carries the three. The first
   scheduled run on it was run 100, at 05:00 on 2026-12-19.
2. **2026-12-18, 13:43 to 13:48, `fe2b88b`**: three merges, in this order - D35, the
   read-only integrity checks' SQLite URI no longer built from the raw path (`a02b5eb`,
   pull request 13); D36, no page of the web interface creates the database (`16fd4c0`,
   pull request 14); a test harness for the sitemap path and a mutation tool - tests,
   tools and their documentation only (`fe2b88b`, pull request 12). Suite inside the new image: 1403 passed.
   `/health` ok, 37 objects; `/`, `/postings`, `/sources` and `/insights` answer 200;
   the deployed code has `db.ro_uri` and `have_database`.
3. **2026-12-20, 09:02 to 09:10, `9266f00`** (pull request 11, merged on 2026-12-19):
   the first part of D33's Phase 1 - ADR-0021, `agent-interface.md`, the core, the
   extractions, the read verbs and the command `vedetta api v1`. Suite inside the new
   image: 1733 passed. `/health` ok, 37 objects; pages answer 200. In production the
   command is in the deployed image only: no gate and no key are installed on the host,
   so no agent can call it.
4. **2026-12-21, 05:39 to 05:46, `8cbf485`** (pull request 15): the entry "an Eightfold
   poll stores how its walk went, and never mails it". Suite inside the new image: 1748
   passed. `/health` ok; pages answer 200.
5. **2026-12-21, 18:29 to 18:38, `cce8d23`** (pull request 17): the entry "a finished
   run's elapsed time comes from its two stamps". Suite inside the new image: 1753
   passed. `/health` ok.
6. **2026-12-21, 21:34 to 21:47, `91b73f8`** (pull request 16): the entry "the optional
   AI review, off by default". Suite inside the new image: 2555 passed. `/health` ok.
   **It is deployed switched off:** there is no `config/review.yaml` in production, so
   the review is off, and `/ai-review` and `/config/review` answer 404. Its schema came
   at a moment chosen for it, not with whichever connection came first: `vedetta
   ai-review` was run once against production and reported `enabled  : no`, sending
   nothing and writing no review; then `vedetta check` counted 45 objects where there
   had been 37, `quick_check` ok. The tables `ai_review`, `ai_state` and `ai_input`
   exist and are empty. Going back to the previous image leaves them in place, empty and
   unused; that image was run against a database holding them, on a copy, before the
   merge. The next scheduled run, run 103 at 05:00 on 2026-12-22, finished and its digest
   was delivered; the three tables were still empty.
7. **2026-12-22, 19:18 to 19:32, `f1b26ad`** (pull requests 18 and 19, merges `c574321`
   and `f1b26ad`): the entries "real employer names removed from the current tree" and
   "a failed first poll is not seeding, and its run is mailed". No schema change. Suite
   inside the new image: 2566 passed. **This deployment did not finish by itself.** The
   command that started the procedure was stopped by its own ten-minute limit while the
   suite, which takes about twelve, was running, and the procedure stopped the next time
   it printed, after the suite had passed and before the interface was recreated. Found
   afterwards: the new image built and tested, the interface healthy on the previous
   image. What remained of the procedure was then run by hand, in its order and with its
   checks: no run in progress and no lock held, the image and the commit the expected
   ones; the interface recreated on the new image; `/health` ok on it, 45
   objects, `quick_check` ok; `vedetta check`, read-only, ok; pages answer 200;
   `/ai-review` and `/config/review` still 404. The procedure is to be started with a
   limit of at least 25 minutes, or detached with a log.

Still open or off, unchanged by these deployments: the optional AI review is off, and
switching it on, by creating `config/review.yaml` from the example and restarting the
interface, is a separate decision, with who may spend decided then (D39); its known
limits, D37 to D44, stay as recorded, and so does D45, the seeding change's. In D31
the top's re-read spent on a stale answer stays open, and whether reading the listing
again ends the daily SHORT is not measured here. D33's gate, its measurements, its
installation and the parity check are not done, and E1 is not confirmed. D32's first
point and D34 stay open.

Earlier entries that say "built, not deployed" or "nothing deployed" are left as they
were written; the living documents (`state.md`, the backlog's status markers for D31,
D33, D35 and D36, ADR-0018, ADR-0021, `agent-interface.md`, a dated amendment to
`working-backwards.md`, and the Eightfold passages of `adding-an-adapter.md` and of the
sources runbook) now say deployed, with the date.

## 2026-12-22 — a rebuilt digest files each posting as its run did: built, not deployed

`vedetta digest --run N` read `run.seeding` alone to decide which postings of run N were
seeded. That flag is 1 only when every source was seeding when the run started, so a run
that polled the sources already watched plus one just added stored 0: live, the new
source's postings were kept out of the digest as seeded; rebuilt, they were listed
under NEW AND WORKABLE, and `vedetta digest --list` called the run NEVER REPORTED for
postings it was never going to report. Now the rebuild decides per source, as the run
did (`vedetta/digest/rebuild.py`): a source was seeding on run N when it has no sighting
from an earlier run, or when the flag is 1, which also covers `vedetta run --seed`; a
posting first seen on run N is seeded when the source whose poll created it, the one of
its earliest sighting on that run, was seeding. Each poll's seeding flag follows its own
source. A rebuilt run is a seeding run, whose digest is not sent, only when every source
polled was seeding and recorded a posting on it, as the run decides after its polls: a
run on which every source was seeding and one poll failed was mailed live and is now
rebuilt to be mailed, where before the dispatch skipped it.

`status.finished_runs` gives each run a `seeded` count by the same rule, and a run is
NEVER REPORTED only when it first saw a posting that was not seeded; a run whose
first-seen postings were all seeded reads "nothing to report". `first_seen` and
`workable` still count every posting the run saw first, and the API's `runs` classifies
with the same count. On a database that has such runs, `--list` can therefore name fewer
runs than before. Seeding is still asked once per source of the run, through the
`sighting_key` index, not once per posting. No schema change; nothing a live run stores
or sends changed. ADR-0008 has a dated amendment; backlog D45 says what stays open. The
API test fixture gained the earlier sighting its source would have had, and one posting
of the `backfill-report` golden moved from unknown to workday with it. Tests:
`tests/test_rebuild_seeding.py`, mutants in `tests/mutations/rebuild_seeding.toml`. Suite
2562 to 2572 passed, 5 skipped, 4 xfailed. Not deployed.

## 2026-12-23 — deployed: a rebuilt digest files each posting as its run did, at `96128dc`

Deployed on 2026-12-23 between 13:04 and 13:18 UTC, moving production from `f1b26ad` to
`96128dc`, by the same staged procedure as the deployments of 2026-12-18 to 2026-12-22:
a file system snapshot and a rollback image taken first; the suite run inside the new
image, 2576 passed, 1 skipped, 4 xfailed; the interface recreated on the new image;
`/health` ok; and `vedetta check`, read-only, ok. It finished by itself. Two merges went
in, in this order: file:line citations realigned in four documents, numbers only
(`af1e6a0`, pull request 21); then the entry "a rebuilt digest files each posting as its
run did" (`96128dc`, pull request 22). No schema change.

What is live now: `vedetta digest --run N` decides per source which postings of run N
were seeded, as the run did, and `vedetta digest --list` and the API's `runs` count
seeded postings by the same rule, so a run whose first-seen postings were all seeded
reads "nothing to report" instead of NEVER REPORTED. Nothing a live run stores or sends
changed. Read afterwards on production, read-only, the digest states of the 104 finished
runs: 89 sent, 7 nothing to report, 6 NEVER REPORTED, 2 seeded, by design. Before the
deployment 8 were NEVER REPORTED: runs 4 and 14, every posting they first saw seeded
(4,275 of 4,275 and 72 of 72), now read "nothing to report".

The daily run of 2026-12-23, at 05:00 UTC, ran before the deployment, on `f1b26ad`; the
first daily run on this code is the one due at 05:00 UTC on 2026-12-24. Since no schema
changed and nothing a run stores changed, going back is the previous image, which runs
against the database as it is.

Measured read-only on the production host on 2026-12-23, after the deployment:
`vedetta digest --list` takes about a minute over the 104 runs, almost all of it in two
counts the change did not touch (backlog D48).

Still open, unchanged by this deployment: D45's third paragraph and the two things its
last paragraph says the change does not do, D46, D47 and D48.

The entry "a rebuilt digest files each posting as its run did" says "Not deployed" and is
left as it was written; the living documents (`state.md` and the backlog's status marker
for D45) now say deployed 2026-12-23.

## 2026-12-23 — two indexes, for the lookups by posting and by run: built, not deployed

`SCHEMA` gains two indexes (`vedetta/db.py`): `sighting_posting` on `sighting(posting_id)`
and `posting_first_seen` on `posting(first_seen_run)`. Without them, rebuilding a run's
digest scanned `sighting` once for every posting the run first saw, to find its platform,
and `vedetta digest --list` read `posting` once for every run to count its postings
(backlog D47, road (a), and D48). Both are `CREATE INDEX IF NOT EXISTS`, which `connect`
runs on every open, so the first open of an existing database builds them; no column
changed and `MIGRATIONS` is untouched. The lookup in `report_for` now says `ORDER BY
g.id`: the platform of the posting's lowest-id sighting, as before, which the index
returns with no sort. The daily run's history query and the API's `posting` use the new
index too; neither query changed, and the comments that recorded the missing index now
say it exists.

Measured on a workstation, on a copy of the production database of 2026-12-15 (96 runs,
795,970 sightings), median of three: the rebuild of run 91 in 0.108 s instead of 101.8 s,
of run 96 in 0.012 s instead of 14.2 s; `finished_runs` in 0.515 s instead of 1.91 s; the
history queries of the 38 sources of a run in 0.72 s instead of 3.59 s; one run's
sightings inserted in 1.188 s instead of 1.079 s on a fresh copy, cold, and in 0.441 s
instead of 0.261 s with the file read first: the index adds 0.1 to 0.2 s to a run of
about 10,500 sightings, depending on whether the file's pages are already in memory. The
first open built both in 0.97 s and the file grew by 8,962,048 bytes (2.0%). The rebuilt
text of runs 4, 12, 91 and 96 is the same byte for byte, and so are the platforms of their
11,406 postings and the 96 rows of `finished_runs`.

After a deploy, the first process to open the database through `connect` builds them,
holding the write lock while it does; `/health`, `vedetta check` and `vedetta api` open
read-only, never build them, and read on without them. Another `connect` meanwhile waits
up to 5 s and then raises `database is locked`, and until they exist so does a `connect`
while a run holds a write for longer. Backlog D47 says how to build them at a moment
chosen for them. On a scratch copy on the production host (870,452 sightings, the deployed
image, the cache warm), built with `CREATE INDEX` directly, they took 1.23 s and 0.54 s,
median of three, and the statement of the two counts of `finished_runs` took 0.48 s
instead of 54.5 s; a cold build is not measured. `vedetta check` and `/health` count two
more objects: the golden file of the API's `check` moved from 42 to 44. Tests:
`tests/test_migrate_existing_db.py`, `tests/test_index_use.py`, mutants in
`tests/mutations/schema_indexes.toml`. Suite 2572 to 2579 passed, 5 skipped, 4 xfailed.
Not deployed.

## 2026-12-24 — D46's three roads measured on scratch copies, and D49 recorded: nothing built

Backlog D46 now records what each of its three roads did when built on a scratch copy and
run against its cases on 2026-12-23: which cases each closes, its size, and the price
measured, including two things the entry had wrong. The order of SOURCE HEALTH already
differs between a live and a rebuilt digest today, and road (c) moves an append in memory,
not a write. It also records the same hole across runs, which none of the three closes: an
established source that fails, answers short, defers the posting, serves it without a
title, or lists it later.

D49 is new: a source added to an employer already watched seeds everything it lists,
including what was published while its old source was failing. The one case on record,
on the copy of the production database of 2026-12-15, is 128 postings seeded on run 91,
2 of them workable and named by no digest. Three rules that cross runs were built on
scratch copies and measured; none is chosen, and both entries stay open.
`docs/sources-runbook.md` now tells whoever adds a source to an employer already watched
what its first poll keeps out of the digest and how to read it by hand. No code, test or
deployment changed; production still runs `96128dc`.

## 2026-12-24 — deployed: two indexes, for the lookups by posting and by run, at `fc0148e`

Deployed on 2026-12-24 between 07:47 and 08:03 UTC, moving production from `96128dc` to
`fc0148e`, by the same staged procedure as the deployments of 2026-12-18 to 2026-12-23:
a file system snapshot and a rollback image taken first; the suite run inside the new
image, 2583 passed, 1 skipped, 4 xfailed; the interface recreated on the new image;
`/health` ok; and `vedetta check`, read-only, ok, with 45 objects. It finished by itself.
One merge went in: the entry "two indexes, for the lookups by posting and by run"
(`fc0148e`, pull request 24). The schema gained the two indexes and nothing else; no
column changed. Before the deployment, on a copy of the production database of
2026-12-15 (37 objects, an older schema), `vedetta check` read it without the indexes,
one `vedetta digest --list` built them, with the rest that older schema lacked, in
0.93 s, listing included, and brought it to 47 objects, and `vedetta check` was ok
afterwards.

The indexes came at a moment chosen for them, as backlog D47 advises, not with whichever
connection came first. After the deployment the production database still had 45
objects and neither index: starting the interface, `/health` and `vedetta check` do not
open it for writing. The first writing open was one `vedetta digest --list` run by hand
right after, away from the daily run. It returned in 6.46 s, the build included; then
the database had 47 objects, `posting_first_seen` and `sighting_posting` among them, and
its file had grown from 494,923,776 to 504,901,632 bytes (2.0%). A second `vedetta digest
--list` took 4.6 s, with the same output byte for byte; on 2026-12-23, before the
indexes, the statement of its two counts alone took about 57 s on the production
database and `finished_runs` whole about 62 s (backlog D48). The listing showed 105
finished runs: 90 sent, 7 nothing to report, 6 NEVER REPORTED and 2 seeded, by design.
`vedetta check`, read-only, afterwards: ok, 47 objects, `quick_check` ok. `/health`, read
about 20 s after that, still answered 45 objects, its integrity check 109 s old: it
counts the objects inside the check it reuses, so the count is as old as that check.

In the interface's container a command run by hand needs `--root /data --config-dir
/data/config`, which the image's entry point gives `vedetta` and that container, running
`vedetta-web`, does not: run without them, `vedetta digest --list` looked for the
database under the image's working directory and failed on the read-only file system,
writing nothing. Backlog D47 and the sources runbook, section 3.1, say why.

The deployment came after the hour of the daily run, 05:00 UTC; the first daily run on
this code is the one due at 05:00 UTC on 2026-12-25. Not measured on the production
database: how long the build of the two indexes alone took, inside the 6.46 s, and a
rebuild of a past run's digest (`vedetta digest --run N`).

Still open, unchanged by this deployment: the seeded counts of D48, and D45, D46 and D49
as their entries say.

The entry "two indexes, for the lookups by posting and by run" says "Not deployed" and is
left as it was written; the living documents (`state.md`, `data-model.md` and the
backlog's D47 and D48, with their status markers) now say deployed 2026-12-24.
- 2026-12-24 — The not-watched report is honest about what it leaves behind: each
  `run.unwatched` row (digest `NOT WATCHED`, dashboard "Not watched", the `sources`
  API verb) now carries `open_postings`, `last_seen`, `last_polled` and `gap`. No
  count and no row changed; the open postings stay open (backlog D15).

## 2026-12-25 — the no-route rule: postings of an employer with no route to poll are ended after notice: built, not deployed

Built on 2026-12-25 (ADR-0022, backlog D15). It is not deployed and has not run on the
production database.

An employer that is enabled but has no enabled, verified source is polled by nobody, so
its open postings stayed open for ever. `vedetta/noroute.py` now ends them, but only
after the employer has been listed in the digest on 28 distinct UTC dates of finished
scheduled runs since its last poll, and never more than 750 postings in one run (all or
nothing; above that the run is HELD). Employers switched off as a whole, and employers
with an enabled, verified source that fails or is silent, stay out. Manual and web runs
never end a posting and never count a day.

- **Schema.** Two tables in `SCHEMA` (`vedetta/db.py`), created by `CREATE TABLE IF NOT
  EXISTS`, no `MIGRATIONS` entry: `no_route_event`, one row for each ending and each
  undo, and `no_route_notice`, one row for each employer a scheduled run listed.
- **Run.** A restore step before the polls reopens what the rule still holds for an
  employer that is back in the polling selection, or for every employer when the switch
  is off. An end step after the polls and `close_missing` ends the due employers and
  writes the notices. An error in either does not stop the run: the failed step is rolled
  back and the digest carries NO-ROUTE RULE FAILED.
- **Digest.** TO BE ENDED, "ENDED, NOT CLOSED", RESTORED, HELD and NO-ROUTE RULE FAILED
  blocks, and subject bits for them. The figure never enters `report["closed"]` or
  CLOSED SINCE LAST RUN. A rebuilt digest reads the blocks back from the run's events and
  notices.
- **Interface.** The posting card reads "Ended: no route", never "Closed", and insights
  leave these postings out; the dashboard has a table "To be ended (no route)"; the
  `sources`, `postings` and `posting` verbs of the agent interface carry the same account
  (`docs/agent-interface.md`). The table of ended batches, on the dashboard and in the
  `sources` verb, lists the 50 most recent.
- **Switch.** `no_route.enabled` in `settings.yaml`, true when absent, validated by the
  configuration store (`config/settings.example.yaml`). A bare `no_route: false` or
  `no_route: true` is accepted and read as the switch. The switch is read strictly: an
  empty `no_route` is on, and any other value that is not a mapping, and an `enabled`
  that is not true or false, is read neither as on nor as off. The run then reports the
  rule failed at the restore step, ending and restoring nothing, and the dashboard says
  the rule cannot run, instead of answering with a 500.
- **Documents.** `docs/data-model.md` (the two tables, a fifth reconciliation rule),
  `docs/sources-runbook.md` section 3.2 (what switching a route off now starts, and how
  to undo it), `docs/state.md`, and the status line of D15 in the backlog.

Tests: `tests/test_no_route.py` holds the tests of the rule, the run, the digest, the web
pages, the API and the switch; keys were added in `tests/test_api_reads.py`,
`tests/test_migrate_existing_db.py` and `tests/test_review_guarantees.py`, and the API
golden files in `tests/api_golden/` carry the new keys; mutants in
`tests/mutations/no_route.toml`. Not deployed. Not run on the production
database: there is no first-run result to report.

## 2026-12-26 — deployed: the no-route rule, at `7c13455`

Deployed on 2026-12-26, moving production from `fc0148e` to `7c13455`, the tip of
`main`. The code merged since `fc0148e` is the not-watched report that says what an
employer still leaves open (pull request 27) and the no-route rule with its documents
(pull request 28; entry of 2026-12-25); pull requests 25 and 26 were documents only.

The rule has run on the scheduled run since then, switched on: the settings in use carry
no `no_route` key, and the rule is on when the key is absent. On the scheduled run of
2026-12-27, the first with the rule, the digest listed five employers without a route as
"to be ended". It ended nothing and restored nothing, as designed: nothing is ended
before 28 distinct dates of finished scheduled runs of notice.

The entry "the no-route rule: postings of an employer with no route to poll are ended
after notice" says "not deployed" and is left as it was written; the living documents
(`state.md` and the status line of D15 in the backlog) now say deployed 2026-12-26.

## 2026-12-28 — postings first seen in a given run, as a permanent filter: built, not deployed

Every posting a run saw first can now be reached at any time, not only from that day's
digest. The postings page takes `first_run=N` and lists the postings whose first sighting
was run N, under the same scope, state and facets as any other selection.

- **Postings page.** The facet reads "First seen in run N" while it is set, and the
  search form and every facet link keep it. A value that is not made only of 1 to 18
  digits is ignored, never an error page. The list shows at most 200 and says "(capped at
  200)" when the cap is reached; the rest are reached by narrowing with another facet.
- **Run page.** `/runs/<id>` gains the link "Postings this run saw first", with scope and
  state open to all, so that none are hidden.
- **Read API.** `postings` takes the selection field `first_run`, as `--first_run N` on
  the command line or an integer from JSON. A boolean, a negative number or any other
  text is refused with `bad_request`. The echoed selection carries the integer, or null
  when the field is not set; `docs/agent-interface.md` lists it.
- **Data.** No data changes and no schema change: the column and its index already
  existed.

Tests: `tests/test_first_run_filter.py`; the API golden file
`tests/api_golden/postings.json` carries the new key; mutants in
`tests/mutations/first_run.toml`. Checked on a copy of the production database: for one
run, the totals the page and the API give equal direct counts, under scope all and under
the default scope. Not deployed.

## 2026-12-28 — a second years rule in the example files: built, not deployed

The example rules gain `seniority-far-above`, a `blocking` gate that reads the same figure
as `seniority-threshold`, with the same two `extract` patterns, byte for byte, and
`compare: { operator: gt, value: 4, ignore_above: 10 }`. It labels postings that ask for 5
to 10 years. `seniority-threshold` stays a warning, and its ceiling drops from 25 to 15:
a larger figure is more often something else on the page than a requirement.

- **Example profile.** `seniority-far-above` sits under `exclude_if` commented out, with a
  line saying to enable it only after a week of reading the postings that carry the
  label. Until then it is a label: it orders postings (blocking weight) but folds none.
  It is also listed among the ids that stay warnings.
- **Production.** Unchanged. A running installation reads its own `rules.yaml` and
  `profile.yaml`; the change reaches new installations and the suite's example config.

Tests: six new tests in `tests/test_years_rule.py`, run against the shipped example
files. They cover where each rule fires and where it stops, that the two rules keep the
same patterns, that the label is not a track match, and that it leaves a posting workable
until its id is listed. Mutants in `tests/mutations/years_rules.toml` break the YAML
itself. Not deployed.

## 2026-12-28 — the digest names the workable seeded postings once: built, not deployed

A source's first poll records what its board already holds as seeded, and those postings
stayed out of the digest entirely: no later run reports them, because they are not new
any more, so a workable posting a newly watched source carried on its first day was never
named in mail. The digest of the run that seeded them now names the ones that pass the
rules, once.

- **Subject.** The seeded bit reads `N seeded (W workable)`, `(0 workable)` included. A
  run with no seeded posting has no bit, as before.
- **SEEDED paragraph.** One more line: `W of them pass your rules: listed once below.`, or
  `None of them pass your rules.`
- **SEEDED AND WORKABLE (W).** A block after the whole NEW list and before EXCLUDED,
  printed only when W is above 0: one line per posting, employer, title, location and
  publication date, sorted like the NEW list (score, then employer, then title), at most
  40 lines. Past 40, the rest is counted and the line points to the run's page, whose
  link "Postings this run saw first" (entry above) lists them.
- **The same-run note.** A line of the block carries `[also seen this run by an
  established source: possibly new]` when a source not seeding on that run also sighted
  the posting on that run: the case of backlog D46, made visible without moving the
  posting out of the seeded ones. One function, `rebuild.same_run_established`, a single
  SELECT, computes it for the live run and for `vedetta digest --run N`, so the two
  digests agree. In the live run it is guarded: if it fails, the run and its digest go
  on without any note and the run's progress notes say so.
- **Unchanged.** A run in which every source seeded still sends nothing; its postings
  are reachable through the run's page, and `vedetta digest --run N --stdout` prints the
  digest it would have been. A digest without seeded postings is byte for byte what it
  was. No schema change and no data change. `docs/sources-runbook.md` says what the
  block and the note are.

Tests: `tests/test_seeded_block.py` (the block, the subject, the paragraph, the note, and
a digest without seeded postings against its bytes from before the change);
`tests/test_rebuild_seeding.py` (the live and the rebuilt block agree, the note in both
polling orders, a sighting on another run gives no note, a failing note query drops only
the note); four assertions in `tests/test_rebuild_seeding.py` and
`tests/test_seeding_failures.py` that said a seeded title appears nowhere now say it is
under SEEDED AND WORKABLE and never in the NEW list. Mutants in
`tests/mutations/seeded_block.toml`. Checked on a copy of the production database with
`vedetta digest --run N --stdout`: the block's count equals a direct count of the run's
workable seeded postings. Not deployed.

## 2026-12-28 — every composed digest is kept, as composed: built, not deployed

Until now the text of a digest existed only in the outbox file, until the runner deleted
it, and in the mail itself: once delivered, what a run had actually said could no longer
be read back. Every text `dispatch` composes is now kept in a new table, `digest_text`,
with what was done with it and when its delivery was recorded.

- **The table.** `digest_text` (run, composed at, action, rebuilt, subject, body, sent
  at) with an index on `(run_id, id)`, in `SCHEMA` and not in `MIGRATIONS`: every
  `db.connect` creates it empty on an existing database. Its SQL is in one place,
  `vedetta/digest/dispatch.py`.
- **Order.** The row is written after the delivery step on each path: after the outbox
  file (host, and mail not configured), after the SMTP send returns, at once for a
  skipped digest. A send that raises keeps no row. A failing write never stops a digest:
  the outcome's detail gains "The text could not be kept." and the delivery goes on.
- **Delivery time.** On SMTP it is set after `run.digest_sent`; on the host transport
  by `vedetta outbox --sent N`, after the delivery is recorded and the queued file
  removed, on the latest `queued` or `unsendable` row of run N. If that write fails the
  command still exits 0, so the runner does not mail the digest again.
- **Reading it.** `vedetta digest --run N --as-sent` prints the kept text (the latest
  not skipped, otherwise the latest) and says on stderr what was done with it and how
  many texts the run has; it reads only. The run page gains a collapsed "The digest as
  composed".
- **REBUILT banner.** Three more lines: the closed count is not rebuilt and reads zero,
  and a rebuilt digest carries no list of sources still polled but absent from the
  watchlist file. `tests/api_golden/digest-preview.json` changes by those three lines.
- **Unchanged.** `vedetta run --stdout` and `vedetta digest --run N --stdout` keep
  nothing. The outbox files and the runner are untouched. `docs/sources-runbook.md`
  (section 3.3) and `docs/data-model.md` describe the table.

Tests: `tests/test_digest_text.py` (one committed row per outcome read through a fresh
connection, the order of row and delivery on each path, a failing insert or stamp that
changes no delivery, an insert or a stamp whose commit fails, which row `outbox --sent`
stamps, `--as-sent` and its choice of row, the run page and its escaping, the banner, and
that no caller reaches `dispatch` with anything uncommitted);
`tests/test_digest_text_existing_db.py` (an existing database gains the table and keeps
every row). `tests/test_migrate_existing_db.py` gains a row for the new table, and
`tests/api_golden/check.json` counts its two new schema objects: both pin the full list of
tables and schema objects, so a new table changes them. Mutants in
`tests/mutations/digest_text.toml`. Checked on a copy of the production database: a
rebuilt digest queued by `vedetta digest --run N` and the text printed by `--as-sent` are
byte-identical. Not deployed.

## 2026-12-28 — every POST of the interface carries the session's form token: built, not deployed

The interface has no login of its own, so a page on any other site open in the same
browser could submit a form to it: overwrite a configuration file, `settings.yaml` and
its `database` path included, triage a posting, or queue the AI review, with nothing on
screen. Every POST now has to carry a token kept in the browser session (ADR-0023).

- **The token.** One per session, `secrets.token_urlsafe(32)`, kept in the Flask session
  and rendered as a hidden `form_token` field in all thirteen POST forms by one template
  helper, `form_token_field()`. Read from the form body only, compared with
  `hmac.compare_digest`. Never rendered in a GET form.
- **The check.** One `before_request` hook in `create_app`, for every POST, the AI
  review's routes included. A refusal answers 403 with a page that says what failed,
  to reload and submit again, and which two lines switch the check off. A refused POST
  to the configuration editor answers 403 with the editor as a GET opens it: the file
  on disk and its digest in the form, a notice that nothing was saved, and the text the
  request carried shown once, read-only, outside every form, so a forged text never
  sits in a form that carries the token. If the file cannot be read for that page, the
  refusal page answers. GET, HEAD and OPTIONS are never refused; no `Origin` or `Host`
  value is read.
- **The switch.** `interface.cross_site_guard` in `settings.yaml`, read on every request:
  `enforce` (the shipped value, and the meaning of no key), `report` (passes and says it
  would have refused) and `off`. A value outside the three, a file that cannot be read or
  parsed, or a document or `interface` entry that is not a mapping enforces, and a valid
  token still passes so the file can be corrected. A bare `off`, `no` or `false`, which
  YAML reads as false, counts as `off`. The dashboard carries one line while the check
  is not enforcing as configured. The editor refuses any other value.
- **The secret key** (backlog item C6). `VEDETTA_SECRET_KEY` is now named in `README.md`
  and `.env.example`, with what happens when it is unset: the token and pending messages
  do not survive a restart, and a form left open across one is refused once.
- **Unchanged.** The session cookie, the handling of the key, every GET route and
  `vedetta/api`. No schema change and no data change.

Tests: `tests/test_cross_site_guard.py` (a walk over every POST rule of the url_map,
the review blueprint included; every rendered POST form carries the token and no GET
form does; a refused request leaves configuration files, triage, saved views, postings
and the AI review's queue as they were; the three modes, the absent key and each setting
that cannot be used, an empty file and a list or scalar document included; GET, HEAD
and OPTIONS never refused; the token in the query string, a header, a cookie, a JSON or
text/plain body, after a wrong duplicate, another session's or an empty one refused; a
refused editor POST shows the file on disk and its digest, keeps the sent text out of
every form, escaped, and pressing what that page offers does not save the sent text;
the fixed words; no rule accepts PUT, PATCH or DELETE), 132 tests. The existing tests
that POST go through a new helper, `tests/form_token.py`, which puts a token into the
test client's session; none of them switches the check off. 78 mutants in
`tests/mutations/cross_site.toml`, all killed. Suite 3049 passed, 5 skipped, 4 xfailed.
Not deployed.

## 2026-12-29 — a polled source the watchlist file no longer names is reported every day: built, not deployed

The sync only inserts and updates, so an employer or a source deleted from the watchlist
file stayed enabled and verified, and every run still polled it without a word. Each run
now names such rows before it polls, and nothing is switched off (ADR-0024).

- **The list.** `run.unlisted` keeps the rows of the polling selection (`verified_sources`,
  called, not copied) whose employer key, platform and identifier the file does not
  mention, each marked "employer" or "source" missing, sorted by employer name ignoring
  case, platform, identifier. The file is read as the sync reads it; the key and the
  platform are turned into text by SQLite's own rule, so a key written as a number
  compares with what the sync stored. An entry with `enabled: false` is in the file.
  Only scalars are compared: a key, a platform or an identifier counts only when it is a
  string, an integer, a boolean, a real, a date, a timestamp or binary data, tested
  before anything else touches it. A list, a mapping, a set or any other object is never
  turned into text, never handed to SQLite and never tested for truth, so an alias chain
  YAML loads cheaply cannot cost its exponential text; it mentions nothing, a key taking
  its entry's sources with it. As a consequence, accepted, a container identifier the
  sync stored as its text is listed every day as not in the file: the error falls
  towards listing. It never raises, whatever value YAML loaded: the dashboard reads the
  file unsynced. Each of these mentions nothing: a shape the sync would refuse; a scalar
  key or platform SQLite cannot bind (an integer beyond 64 bits, or a string UTF-8
  cannot encode, such as a lone surrogate); an identifier that is an integer too long to
  write as text (more than 4300 digits, from hex, binary or octal text in the file). Any
  other error in the conversion propagates. The run's call is not guarded.
- **The digest.** After NOT WATCHED, "STILL POLLED, NOT IN THE WATCHLIST FILE (read:
  <file>)", one line per source, closed by a note that deleting an entry switches nothing
  off and that `enabled: false` stops one. The subject gains "N polled, not in watchlist
  file", N counting sources, right after the failing sources. NOT WATCHED adds ", not in
  the watchlist file" to the gap of an employer the file does not name. A complete file
  renders the digest as before, byte for byte; a rebuilt digest carries an empty list.
- **The interface.** The dashboard shows the same rows in a table after "Not watched",
  with the sentence and the file read, and its Not watched gaps match the digest's. The
  Sources page tags each such row "not in the watchlist file". No control is added.
- **Unchanged.** `sync_watchlist`, the no-route rule, `vedetta/api` (its `unwatched` is
  read without the watchlist, and every golden file is identical) and every write of
  `enabled`. No schema change and no data change. A guard against the example watchlist
  being synced into a populated database is recorded as backlog D50, not built.

Tests: `tests/test_unlisted.py` (an employer deleted, still polled, still enabled and
named in the block and the subject; a deleted source of a kept employer, beside a second
source on the same platform; a source moved under another employer; switched-off and
unconfirmed rows not listed; an empty, comment-only or employer-less file listing every
polled row and disabling none; the complete file's digest and subject identical to a
report without the list; the subject bit counting sources and its place; the gap words
in the digest and on the dashboard and never in the API's answer; the example file
named; the order; a rebuilt digest's empty list; nothing written; every scalar the sync
accepts compared against itself, a string, an integer, a boolean, a real, a date, a
timestamp and binary data, each as key, platform and identifier, a platform in
capitals, duplicates; a container identifier the sync stored, a list and a mapping,
listed; every shape the sync refuses raising nothing; every family of value YAML loads,
as key, platform and identifier, an integer too long to write as text and surrogates
in three forms among them, raising nothing in the list, the gaps, the dashboard and
the Sources page and hiding no other row; a list, a mapping and a set that raise on any
use, as key, platform and identifier, never used and mentioning nothing; an alias
chain 22 levels deep at each place, listed right with both pages answering; an error
of the conversion outside the caught set, for a key and for a platform, a failure of
str() on an identifier other than ValueError, and a failure of the polling selection,
all propagating; the dashboard table, its file name and its absence; the Sources tag
present and absent), 175 tests. 53 mutants in `tests/mutations/unlisted.toml`, all
killed. Suite 3224 passed, 5 skipped, 4 xfailed. Not deployed.

## 2026-12-30 — each SILENT entry says what is at stake and what switching it off does: built, not deployed

A SILENT entry said for how many runs a source had not answered, and nothing of what that
cost: how many of the employer's postings had gone unseen meanwhile, and whether
switching the source off would leave the employer a route or put it under the no-route
rule (ADR-0022). Nothing is closed or switched off by this change.

- **The counts.** `run.silent_stakes` copies the rows of `silent_sources` and adds the
  employer key, the employer's open postings matched by `facets.unseen_clause` (unseen
  for `SILENT_AFTER` runs or more), the same with `workable = 1`, and whether the
  employer has another enabled, verified source. Counted in `posting` alone, never
  joined to `sighting` or `label`, so a posting counts once. The counts are per
  employer: two silent sources of one employer show the same. `silent_sources` is
  unchanged, its rows keep their seven keys, and the API does not call the new function.
- **The digest.** Under each SILENT entry, after its lines and at their indent: "N open
  postings of this employer unseen for T runs or more, W workable", left out when N is
  0; then, said per entry and always, "to stop watching it, set enabled: false on this
  source in the watchlist file;" and what that does in the entry's case. With no other
  enabled, verified source and the no-route rule at work: its postings stay open and
  counted until then, and with it off the employer has no route to poll, so they are
  listed under TO BE ENDED and ended after D run days. With no other source and the
  rule switched off (`no_route.enabled: false`): the employer has no route to poll and
  its postings stay open. With another enabled, verified source (it may be silent
  itself): the employer keeps it and is not listed under TO BE ENDED, but postings its
  remaining sources do not list can then be closed, since their complete polls close
  what they do not list. An enabled source that is not verified is not another source
  here. T is `run.SILENT_AFTER` and D is `noroute.WAIT_DAYS`, both read at each call. The
  section's closing note is unchanged.
- **The run.** The call sits after the polls are committed, beside the same-run note,
  guarded the same way: on an exception the entries print as before, without counts or
  sentence, and the reporter says "silent stakes not computed, SILENT entries carry no
  counts: ...". Only SELECTs, so nothing to roll back.
- **The dashboard.** The Silent table gains "Open postings unseen": "N (W workable)", N
  linking to the employer's unseen postings at scope all, a plain 0 when none. Guarded:
  on an exception the table shows as before, without the column, under "The unseen
  counts could not be computed." The sentence on switching off is not on the page.
- **Unchanged.** `close_missing`, `silent_sources`, `verified_sources`, the no-route rule,
  `facets` and `vedetta/api` (every golden file identical). No schema change and no data
  change. The runbook describes the new lines under section 3's table.

Tests: `tests/test_silent_sources.py` gains 38 (the counts with postings at the threshold,
one run short of it, closed, of another employer, with several sightings and labels; the
counts equal to the postings filter at scope all and workable; the rows given left
unchanged; `silent_sources` keeping its seven keys at threshold 0 and by default; the
other route counted only when enabled, verified and the same employer's, never the silent
source itself; two silent sources of one employer, each printing the other-source lines;
a second route that re-sighted the postings giving zero and no count line; the exact
words, singular and plural, the threshold and the day count read from their modules; no
count line at zero with the lines on switching off kept; each entry's own case; the
no-route lines with the rule's state absent, failed, held, deferred or not scheduled, and
the lines of the rule switched off, with no TO BE ENDED in them; the other-source lines
whatever the state; an employer whose other source is enabled but not verified, through
`run.silent_stakes` and the render; the count line and those lines after a poll's own
note; an entry without counts printed as before; ten failing runs through `run.execute`
closing nothing and printing the lines; a failing query in the run, with the digest
queued and the reporter's note, and its unbroken control; the dashboard's linked and
bare-zero cells, the exact query string, the link followed, and the failing query giving
the notice without the column; both guards also against a sqlite error, which is no
RuntimeError; a second source that lists other postings, whose complete poll closes what
it does not list once the silent one is switched off, the employer never under the
no-route rule; unseen postings none of them workable, shown as the linked count with
"(0 workable)"). 46 mutants in `tests/mutations/silent_stakes.toml`, all killed. Suite
3262 passed, 5 skipped, 4 xfailed. Not deployed.

## 2026-12-30 — the digest names the postings a figure alone excluded, and a relabel says how many changed side: built, not deployed

A rule that reads a figure from the advert (an `extract` rule, such as the example's
`seniority-far-above`) folds a posting away once its id is under `exclude_if`, and a
posting a misread figure folded was one line of the digest's plain excluded list
(employer, title and location, up to 40), with nothing on it saying that a figure
excluded it, which figure, or where the advert is. And a relabel said how many postings
were workable and excluded afterwards, never how many it had turned over.

- **The digest.** In EXCLUDED BY YOUR PROFILE, after the paragraph "Listed in full below
  ...", the excluded postings that pass the test below are named first, under "Excluded
  only by a figure read from the advert (K). A misread / figure hides a posting: check
  each against its advert." Each entry is the plain list's line, the blocking labels
  through the usual reason line ("[blocks] asks for 5 or more years of experience -
  figure read: 6"), and the link when the posting has one. A posting qualifies when it
  has at least one blocking label (a label whose `explain` is one of its `blocked_by`
  reasons) and every one of them was produced by `rules` and carries a value, and every
  reason in its `blocked_by` is the `explain` of one of its labels (a reason no label
  carries, left behind by a relabel with a profile that is not configured or split from
  a longer one in a rebuilt row, means something other than a figure may have excluded
  it, and it is not named); no rule id is named in the code. Reasons are matched by
  their text, so a posting whose figure label shares its `explain` word for word with a
  label that has no value is not named either. At most 40, then "... and N more of
  these, all visible in the interface". The plain list after it holds the other excluded
  postings, the 41st qualifying one and later included, capped at 40 as before, and its
  remainder counts what is left of that list. The block's count, the per-reason counts
  and the subject are unchanged, and the block ends with one blank line in every case.
  With nothing that qualifies the digest is byte for byte what it was, live and rebuilt
  (`vedetta/api`'s golden digest included). The rows come from the run's report and,
  rebuilt, from the database (`digest/rebuild.py`, unchanged).
- **The relabel.** `run.relabel` reads each posting's stored `workable` with its id,
  before its labels are deleted, and returns two more counts: `to_excluded` (workable
  before, excluded after) and `to_workable` (the reverse), always present, 0 when
  nothing moved. Without a configured profile no verdict is written, so nothing is
  counted as moved. The existing keys keep their names and meanings. The command line
  prints "  moved    : A from workable to excluded, B from excluded to workable" after
  the excluded line; the interface's message says "Changed side: A from workable to
  excluded, B from excluded to workable." after "... excluded and still listed."
- **The runbook.** Section 3.5, "A rule that reads a figure: label first, exclude
  later": the Check reads titles only and why, what the moved counts and the label
  filter say, and which digest lists the postings folded when the id joins `exclude_if`.
- **Unchanged.** `run.label_posting`, `profile.blocked_by`, `digest/rebuild.py`,
  `vedetta/api` (every golden file identical). No schema change and no data change.
  `tests/mutations/seeded_block.toml` SB14 anchors the plain list's last lines, which
  changed: its anchor is updated, the mutant is the same. The stub relabel of
  `tests/test_web_no_database.py` returns the two new keys, which the message reads.

Tests: `tests/test_excluded_by_figure.py`, new, 22 (the heading and the three lines of
an entry word for word, and its first line without a location as the plain list's; a
posting also excluded by its location, one excluded by a profile label with a value, one
by a rules label without a value or with an empty one, and one with no blocking label,
none of them named; two blocking rules labels with values named, with only the blocking
labels on the reason line; an entry without a link; 41 qualifying beside a plain list of
46, with both remainder lines and their numbers; exactly 40 with no remainder, and a
plain list of exactly 40 beside a named one with none; a figure posting with no reason
at all and one with a reason no label carries, through a relabel with a profile that is
not configured and through a reason containing "; ", live and rebuilt, not named; the
digest rebuilt for the run that saw a folded posting first naming it, and not the
seeding run's nor a later run's; every excluded posting named, with one blank line at
the end; a live and a rebuilt report with nothing to name, byte for byte as before; the
subject; a run made through `run.execute` with fake boards and rebuilt, naming the same
postings with the same entries). `tests/test_relabel.py` gains 7 (postings moving each
way, one with no stored text, one staying; one with no stored text turning workable; a
second relabel at once giving 0 and 0; both keys present and 0 at an unchanged
configuration; no move counted without a configured profile; the command line's exact
line after the excluded line; the interface's exact sentence). 35 mutants in
`tests/mutations/years_sublist.toml`, all killed. Suite 3291 passed, 5 skipped, 4
xfailed. Not deployed.

## 2026-12-30 — a poll writes one note for its retried requests, not one per request: built, not deployed

D9. `retrying` appended one note for every request it had to ask again, and since the
SmartRecruiters detail read goes through it as Workday's and Eightfold's do, a board
that flaps wrote one note per advert read: at the production detail budget of 150, about
150 notes and 16 KB in a single `source_poll.note`. `refused()` and `deferred()` already
sum their requests into one note; the retry note now does the same.

- **The note.** `Adapter._retried` (`vedetta/adapters/base.py`) records each retried
  request `retrying` would have noted and keeps ONE note for the poll, created at the
  end of `notes` by the first such request and rewritten at that index afterwards; notes
  written before or after it are not moved or touched. With one request recorded, the
  note is that request's sentence from `_retry_note`, byte for byte as before. With two
  or more it reads "N retried requests are summed here: R answered 200 on a retry, K
  kept an answer that was not 200. For example: ...", both counts always printed, 0
  included, followed by the sentence of the first request whose last answer was 200 and
  that of the first request that kept another answer, each only when its count is not 0,
  joined by "; ". The two kinds are never merged into one count, and "the retry is what
  produced this listing" appears only inside the quoted sentence of a request whose last
  answer was 200. A summed note is its fixed words, two counts and one or two quoted
  sentences however many requests it counts, so its length depends on the references it
  quotes: on 150 retried adverts whose quoted description ("the advert at ...") is 39
  characters long it is one line of 244 characters when all answered 200 on their third
  attempt, 383 when a third of them ran out.
- **What it holds.** Only the requests recorded there: a request refused on a bare 429
  is in the refusal note, one whose last attempt raised leaves no retry note, and the
  poll's first re-ask after a bare 429 that was answered 200 stays unsaid and is not
  counted (`_worth_saying`, unchanged).
- **Unchanged.** `_retry_note`, `refused`, `deferred`, `note`, `client`, `RETRY_ON`, the
  waits, what `retrying` returns or raises, and `incomplete`, which a retry still never
  sets. No adapter module changed; the change reaches every adapter through `retrying`.
  No code reads a note's wording. `vedetta/api` unchanged (every golden file identical).
- **A known limit, left as it is.** `_retry_note`'s second sentence says "the attempts
  were spent" also when a retried request ends on a status that is not retried with
  attempts left (a 503, then a 404). This change quotes that sentence and does not touch
  it.

Tests: `tests/test_retry_note.py`, new, 14 (150 retried requests, 100 answered 200 and
50 not, leaving one note of under 600 characters with both counts and the first of each
kind word for word; three requests that all ran out, with no rescue phrase in any note;
four that all answered 200, with no "attempts were spent"; the examples the first of
each kind whatever order they came in; a 200 first and five spent after, counted 1 and
5; a 503 then 404 and a 503 then 403, which stop with attempts left, counted with the
answers that were not 200; a 503 then 204 and a 503 then 201, which are not 200, counted
the same way; a single request of each kind leaving its old sentence byte for byte; the
note keeping its index after an identity note and before a refusal note and a plain
note, all three untouched; the unsaid first bare-429 re-ask not counted and a second one
counted; an unsaid re-ask lending no 200 example to a poll of spent requests;
`incomplete` False; a 20-advert flapping board read through the SmartRecruiters and the
Workday detail reads, leaving one note that the backlog's query still matches). The
Eightfold test of a detail that answers 503 every time asserted two retry notes for its
two adverts; it now asserts the one summed note, with 0 answered 200. 14 mutants in
`tests/mutations/retry_note.toml`, all killed; `tests/mutations/sitemap_fetch.toml`,
whose two anchors in `adapters/base.py` are unchanged, all killed. Suite 3305 passed, 5
skipped, 4 xfailed. Not deployed.
