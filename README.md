# Vedetta

[matteomastore.com](https://matteomastore.com) &nbsp;·&nbsp;
[![tests](https://github.com/matteooxx/vedetta/actions/workflows/tests.yml/badge.svg)](https://github.com/matteooxx/vedetta/actions/workflows/tests.yml)

A self-hosted monitor for employers' **own** job boards. Once a day it reads the
careers listings of the employers you choose, works out what is genuinely new,
labels each posting with the facts that decide whether it is worth your time, and
sends you one email.

*Vedetta* is Italian for a lookout: the one who keeps watch and signals, and does
not decide what the signal means.

It watches employers' own boards, not job aggregators. No account anywhere, no API
key, no paid service, nothing published to the internet. The one exception is opt-in:
the optional AI review, off by default, needs an account and a key, and may cost money,
only if you point it at a hosted model.

## The one idea worth knowing

**Nothing is ever hidden.** Labels decide the *order* of the digest, never what
appears in it. A posting the ranking dislikes is still there, further down, with the
reasons shown so you can disagree with them.

That is not a stylistic choice. A filter that wrongly drops a posting fails
*silently* — nothing ever tells you it happened — while an irrelevant posting costs
you two seconds of reading. The asymmetry is the whole design.

The same reasoning runs through the rest of it:

- **Every source is polled and every poll is recorded**, including failures and
  empty results. A source that breaks appears in the digest. Silence is never
  allowed to look like "nothing new".
- **An employer with no working route is listed as unwatched**, rather than simply
  being absent.
- **Several routes to the same employer are polled where they exist.** If one goes
  quiet while another still answers, that is a detected fault, not a closed job.
- **A posting that might be a duplicate is shown twice and flagged**, never merged
  away. Merging wrongly hides something; a duplicate costs a glance.

## Enrolment is a human act

A source is only polled once it has a `verified_on` date — meaning a person looked
at real postings from it and confirmed they belong to the employer they asked for.

This is not ceremony. While building this, two completely independent automated
methods each returned a *different company* than the one requested: one returned a
road-paving contractor in Florida as an asset manager, another returned a Brazilian
business school as a technology firm, and a third returned a vendor's demo board
whose single posting was titled "Test Position". All three looked like success —
HTTP 200, valid JSON, plausible row counts.

An employer silently bound to the wrong board produces a permanently empty feed that
is indistinguishable from a quiet employer. So automatic discovery may *propose*; a
human *enrols*.

## Install

Requires Python 3.11 or newer.

```sh
pip install -e .
cp config/profile.example.yaml   config/profile.yaml
cp config/settings.example.yaml  config/settings.yaml
cp config/watchlist.example.yaml config/watchlist.yaml
cp config/rules.example.yaml     config/rules.yaml
cp .env.example .env            # then chmod 600 .env
```

The shipped `*.example.yaml` files are used as a fallback when their real
counterparts are absent, so a fresh clone runs immediately. The shipped watchlist
names invented employers, so that first run reports their sources as failing until
you replace it with your own. `review.example.yaml` is the exception: it is never
read in place of `review.yaml` (see the optional AI review, below).

```sh
vedetta init             # create the database, load the watchlist
vedetta run --stdout     # poll and print instead of sending
vedetta run              # poll and send the digest
vedetta run --record DIR # as run, also writing one capture per source to DIR (outside the repo, on a copy)
vedetta replay DIR       # the current adapters on those captures: no network, no database (--guard: the runner's checks)
vedetta check            # read-only integrity report
vedetta relabel          # re-apply rules and profile to postings already stored
vedetta outbox           # digests queued but not yet delivered
vedetta digest --list    # runs that found postings and reported none
vedetta dedupe           # postings stored twice, reported before anything changes
vedetta backfill-text    # store the text of postings collected before it was kept (Greenhouse; --apply writes)
vedetta reread-text      # re-read the advert of postings stored with only their listing row (Workday, SmartRecruiters; --apply writes)
vedetta ai-review        # the optional AI review: a report; --probe, --show ID, --drain --limit N (--queue N, --unqueue, --retry ID: --apply writes)
```

The first run after a watchlist change **seeds silently**: it records what already
exists and sends nothing, so adding an employer never produces an email with several
hundred items in it. A first poll that fails, or finds nothing, seeds nothing: that run
is mailed, with the failure under SOURCE HEALTH, and the source seeds silently the first
time it answers. To add a source, or to repair one that broke, follow
`docs/sources-runbook.md`.

## The interface

The digest is the product; the interface is for the half of the work a daily email
cannot do. It runs as a long-lived process beside the scheduled run, reads the same
database and edits the same configuration files — there is no second store and no
import step.

```sh
pip install -e ".[ui]"
vedetta-web              # 0.0.0.0:5003, or set VEDETTA_WEB_HOST / VEDETTA_WEB_PORT
```

It holds nothing back that the digest shows, and adds four things:

- **Faceted filtering** over location, employer, technology, label, working pattern,
  age and your own triage, multi-select within a facet and intersected across them.
  Each facet counts its options as if it were not filtered itself, so picking Ireland
  never makes Poland read zero. Locations are a two-level tree — a country covers
  everything inside it, so picking one finds the postings that named only a city.
- **A triage ladder** — interested, applied, screening, interview, offer, rejected —
  kept as append-only history, so clearing a decision does not erase that it was made.
- **Insights** that are counted rather than asserted: which employers are actually
  hiring, which postings have been reposted, which have gone stale.
- **The configuration files, editable in the browser**, with comments preserved, a
  concurrent edit detected rather than overwritten, a timestamped backup on every
  write, and a **Check** button that validates without saving and then says what the
  change would do to the postings you already have. Each file also carries a prompt
  you can hand to your own assistant to write it from your CV — it is told to ask
  about anything your CV does not say rather than invent it.

Run it behind whatever you already trust. It has no authentication of its own, and
the author's own deployment binds it to localhost and publishes it over a private
network only.

Every form it submits carries a token kept in your browser session, and a POST without
it is refused, so a page on another site cannot change your files or your triage
(ADR-0023). `interface.cross_site_guard` in `settings.yaml` is `enforce` by default;
`report` lets such a request through and says so, and `off` switches the check off on
the next request, without a restart.

`VEDETTA_SECRET_KEY` (in the environment file) is the key that signs that session. Set
it to a long random value, for example the output of
`python -c "import secrets; print(secrets.token_hex(32))"`. When it is unset the
interface makes a new key at every start: the session's token and any message still to
be shown do not survive a restart, and a form left open across one is refused once.
Reload the page and submit again.

## The optional AI review

**It ships off**, and an installation that never switches it on sees no change but
three empty tables in its database. It is on only when `config/review.yaml` exists and
says `enabled: true`: copy `config/review.example.yaml` to `config/review.yaml`, fill
in the `provider` group, a `brief` and at least one criterion, set `enabled: true`, and
restart the interface. The example itself is never read in place of `review.yaml`.

What it is: a second reading of each workable posting, **on a page of its own**. A
model marks each of your criteria against the advert and quotes the advert for each
mark; the program adds the marks up by arithmetic it shows. A mark whose quotation is
not in the advert as sent is never treated as verified. The digest, the postings page,
your triage and what is workable are untouched, and no score orders, filters or marks
anything outside that page. Nothing about it is validated against your own judgement.

What it sends: the program's fixed instructions, your brief and criteria, and each
posting's title, location and stored text (ADR-0018, G7), with the request settings
of the `provider` group — anything you put in `provider.extra` is sent as written.
Where: to the one server at `provider.url`. With `provider.hosted: false` an address
that resolves to the public internet is refused before anything is sent, with one
limit: the name is resolved again when the connection is made, and an answer that
changes in between is not caught. A hosted provider is reached over https; its key
lives in the environment, never in a file the interface edits, and is sent only to the
host it is pinned to (`.env.example`). The two hosted dialects have been exercised
against mocks only. The scheduled run never calls the model, and needs neither its
address nor its key (G8).

`limits.daily` is **not** a bound on what it spends: it bounds only the reviews the
program starts by itself. The page's Queue and Try again buttons, `vedetta ai-review
--queue N --apply`, `--retry ID --apply`, `--drain` and `--probe` are outside it, and
the interface has no login, so whoever can reach it can spend. Whoever can reach it can
also edit `review.yaml` in the browser, `provider.url` included: with no key
configured, the adverts and your brief then go where that address says; with a key, the
pin refuses to send anything. The decision, with what it guarantees and what it does not
claim, is [ADR-0018](docs/decisions/ADR-0018-optional-ai-review.md).

## Configuration

Code holds mechanism; configuration holds your case. There is nothing about any
particular person or job market in the source.

| File | What it holds |
| --- | --- |
| `config/profile.yaml` | what you can actually take on: where you may legally work, which seniority, which technologies you claim, which kinds of role you are after |
| `config/watchlist.yaml` | which employers, on which platforms, with which identifiers and verification dates |
| `config/rules.yaml` | what counts as a blocker, a warning or a good sign |
| `config/settings.yaml` | database path, digest time and recipients, ranking weights, which discovery techniques are enabled |
| `config/review.yaml` | the optional AI review: off unless this file exists and enables it; where the model is, your brief and your criteria |
| `.env` | credentials only, never committed |

### Rules are data

A rule is a few lines of YAML with a human-readable explanation, and that
explanation is what appears next to the posting in your digest. If you cannot write
a one-line reason a person would accept, the rule is not ready.

```yaml
- id: language-gate
  kind: gate
  severity: blocking
  explain: "requires a language outside the profile"
  when:
    - '(?i)\b(fluent|required)\b[^.]{0,60}\b(french|german)\b'
  unless:
    - '(?i)\b(french|german)\b[^.]{0,50}\b(asset|a plus|nice to have)\b'
```

**The `unless` clause is the heart of it.** A language listed as *required* kills a
posting; the same language listed as *a strong asset* does not. Without that
distinction a language rule is wrong about half the time.

Two other keys matter:

- **`field: title | body | all`** — what the rule reads. The first real run labelled
  a "Senior Backend Engineer" as early-career, because the word "graduate" sits in
  almost every long job description's boilerplate. Level and cluster rules read the
  title; gates read everything.
- **`weight:`** — overrides the severity's default contribution. Use it so that
  being in a target role cluster outweighs merely being at the right level;
  otherwise an "Associate Renewals Manager" ranks alongside a "Cloud Engineer",
  which the first real run did in fact do.

Ranking is a plain sum over the labels. Deliberately arithmetic over visible facts
rather than a learned similarity, so the order can be explained in one line and
argued with.

## Platforms

One adapter serves every employer on a platform, so coverage grows per platform
rather than per employer.

| Status | Platform |
| --- | --- |
| Implemented | Greenhouse, SmartRecruiters, Workday, Ashby, Eightfold, sitemap + schema.org `JobPosting` |
| Designed, not yet written | Lever |

Greenhouse, SmartRecruiters, Workday and the sitemap path reach 36 confirmed sources
across 40 employers on the author's own watchlist — 21 on Greenhouse, 6 through the
sitemap path, 5 on SmartRecruiters, 4 on Workday. The Ashby and Eightfold adapters were
deployed on 2026-12-09, and the watchlist entries of their sources applied the same
day.

The sitemap path deserves a note: many careers sites publish `sitemap.xml` listing
every job URL, and their detail pages carry schema.org `JobPosting` markup because
Google for Jobs rewards it. That combination needs no API, no tenant and no
identifier — one request gives the whole set, and detail pages are fetched only for
URLs that are new. It is the only path here that does not care what software the
employer bought.

Its one catch: the pattern separating job pages from content pages **must be
configured per source**. A single global pattern was wrong in both directions within
one hour of testing — too loose it matched `careers-blog`, too strict it lost an
employer whose jobs live at `/careers/<uuid>`.

## What it deliberately does not do

- **Apply to anything.** It does not write CVs, fill forms or submit applications.
- **Judge fit on the list.** It extracts and labels facts, and the list and the
  digest carry no verdict. Whether a posting is worth an application is a decision it
  leaves to you, because a label can be argued with and a verdict can only be trusted.
  The optional AI review is the one exception, kept to a page of its own and off by
  default.
- **Scrape aggregators or social networks.** Employers' own boards only.
- **Expose anything.** It is a scheduled batch job that sends mail.

An optional external worker can be pointed at for *extraction and labelling* on
pages that resist deterministic parsing. It is off by default, the program is fully
functional without it, and it is never allowed to produce a verdict. The optional AI
review is a separate thing, on a page of its own (ADR-0018).

## Being a good citizen

By default, requests identify themselves: the User-Agent names the program and what
it is for. A source can be set in the watchlist to present a web browser's
User-Agent instead (`identify_as`; the decision is
`docs/decisions/ADR-0019-per-source-identification.md`). No source does unless its
own entry says so, and one that does is visible: every poll that sends a request
under such a profile records the profile and the exact string sent, and the digest
prints that line. One poll per source per day, and detail pages fetched
only for postings that are actually new. On a quiet day, with nothing new, a source
costs its listing and no more, and what that is depends on the platform and on the
size of the board: one request on Greenhouse and on Ashby; one per 100 postings, at least one, on
SmartRecruiters, which stops at 15 pages; one per 20 postings, at least one, on
Workday, which stops at 40 pages; and on a sitemap `robots.txt` and the source's own
sitemap, up to two more sitemaps that `robots.txt` declares, and one for each sitemap
an index among them lists — from two requests to thirteen at most. Only Workday and
Ashby ask a listing page again when the server falters, up to twice more. These are
counts of the requests the program starts: a redirect the server answers with is followed, and
each hop is one request more. A profile changes none of these numbers.

Two gaps, stated rather than hidden. The sitemap adapter fetches `robots.txt`, but
only to read the `Sitemap:` lines it then walks: it ignores every `Disallow` rule,
and so does the rest of the program. The Greenhouse, SmartRecruiters, Workday and
Ashby adapters never fetch the file at all. And no request is conditional: nothing stores
an `ETag` or a `Last-Modified`, so a board that has not changed is read again in
full.

The project claims robots compliance for **no** source — as it already says — and no
code evaluates `Disallow`, which is unchanged. For a source carrying a browser profile
there is one thing more to say: the override goes **against a convention**, and the
convention is the User-Agent one: that the field identifies the software making the
request. By convention the `robots.txt` group that applies to vedetta is the one
named by its own token, whatever User-Agent it sends; `browser-vedetta` keeps that
token in what it sends and `browser` does not. The program chooses no group, because
it evaluates no rule in the file.

## Licence

MIT. The adapter designs for several enterprise platforms were informed by reading
[`ats-scrapers`](https://github.com/kalil0321/ats-scrapers) (MIT), which is worth
your attention if you need breadth rather than a personal watchlist.
