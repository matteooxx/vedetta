"""Re-read the advert of a posting whose stored text is only its listing row.

Twenty postings in production hold, as their whole stored text, the title and
location of their listing row: their advert was asked for and refused with 429 and
no `Retry-After`, so `_read_entry` appended no body and the posting was recorded
from the listing alone. They are not budget-thin - that board brings about ten new
keys per run against a budget of 150, so the budget never bound. This command exists
for the refusal-thin rows.

What it will probably do on its first real run is ask the same tenant again and be
refused again. The value is then not the rewrite but the RECORD: twenty rows that
were silently thin become twenty rows reported as still refused, one line per
posting. A row nobody can account for is the silence this project exists to prevent,
and "we were refused" is an account.

The text is read through the adapter's own `_read_entry` (`workday.py:237`,
`smartrecruiters.py:109`), which `fetch` also calls. One formula, for the reason
`backfill.py:11-14` gives: a second answer to "what does this posting say" drifts
from the first, and the posting keeps whichever was written last.

Workday and SmartRecruiters only. Greenhouse keeps the whole job in `raw` and is
`backfill-text`'s business; the sitemap adapter drops the entry on purpose.

A command, never a start-up step: it rewrites data, so a person decides when. It is
also the only command here that both reads somebody else's server in bulk and writes
what it reads, which is why it reports by default and writes only with `--apply`.

WHAT IT DOES NOT DO.

It writes no `sighting`: nothing was listed, one advert was re-read.

It does not touch `posting.location` or `posting.location_norm` - operator decision,
2026-11-28. `posting_place`, `is_remote` and `is_hybrid` are written only inside
`label_posting` (`run.py:358-364`), which this command is forbidden to call, so a
location rewrite would leave all three stale with nothing to force a relabel; and
`location_norm` is what reconcile rule 2 matches on (`run.py:249-260`), so rewriting
it would change which postings merge in FUTURE runs. A Workday posting whose listing
said "2 Locations" keeps that location, today as well.

It changes no label. It lists the postings whose verdict WOULD change and names the
rule, because `relabel` reports totals only and a flipped verdict would otherwise
appear in no digest.

THE FIVE BUCKETS, and why the status alone decides them.

"Rewritten" is decided first, and it means the adapter APPENDED A BODY - not
merely that the text changed. A non-200 carries no text, so no row can land
in two buckets. Everything else is decided by the FINAL status:

    NOT_ASKED  -> no advert to read, and never will be
    429        -> still refused
    None, 5xx  -> not heard
    anything else, carrying nothing more than the listing -> still no advert

"Not heard" is its own bucket because a 404 files as "still no advert" - a 404 is an
answer - and by that same reasoning a transport failure on every attempt, or a 5xx
exhausted on the last, is not an answer at all. Filing those as "no advert" would
tell the operator an advert is absent when the tenant was never heard.

THREE LIMITS OF THAT RULE, stated rather than hidden:

* a 403 block page files as "still no advert", because it is an answer and is not a
  429 - so a tenant blocking us with 403 reads as having no advert;
* a 429 carrying a usable `Retry-After` followed by a 5xx or a transport failure
  files as "not heard" rather than "refused", which is right under this project's
  semantics, where a 429 with `Retry-After` is a throttle and not a refusal
  (`base.py:72-80`);
* cutting the other way, a 429 with a usable `Retry-After` on all three attempts
  ends as a final 429 and files as "still refused", although it was throttled three
  times and never refused.

The status rule cannot tell those apart. That is the price of deciding on the status
alone, and it is the accepted price: two designs that tried to do better were both
wrong - one classified by `self.refusals`, which is empty whenever the last attempt
is the 429 (`base.py:389-392`), and one treated a missing status as a refusal, which
reports a board we never reached as a board that said no.

`NOT_ASKED` (`workday.py:59`) gets a bucket of its own rather than a share of "still
no advert". The other four buckets are statements about the tenant; this one is a
statement about our own stored row - the listing entry carries no `externalPath`, so
there was never an advert to ask for and no request was sent. It is also the only
bucket that is FINAL: every other one is worth asking again on another day, and this
one never will be. That is the most useful thing such a row can tell an operator, so
it gets its own line. It is tested for BEFORE any comparison against a real status,
as `workday.py:47-58` requires: a chain reaching `elif status != 200` first files it
as a retryable non-200, which is the opposite of what it means.

A DOCUMENT THAT CARRIES A PLACE BUT NO ADVERT IS NOT A REWRITE, and this is the
one case the plan's seven rows do not cover. Workday's listing hides a
multi-site posting behind "2 Locations" - 42 of 127 on the first board tested
(`workday.py:28`, `:276-279`) - and `_read_entry` replaces that count with the
detail document's real places whenever it has them (`workday.py:281-283`). So a
200 whose `jobDescription` is EMPTY still changes the text: the title stays,
and the "2 Locations" beside it becomes "Dublin, Ireland". Nothing was
read, and the text is not what it was.

Reading that as a rewrite is the worst outcome available here, and not because
of the text. Four things follow from it: the report says "the advert was read"
where no advert was read, on the line the operator reads to decide whether to
apply; `--apply` writes it and stamps `origin` `late-read`; `posting.location`
keeps the count, so text and column disagree in a way the normal path never
produces, because first sight stores the substituted location with the text;
and - the one that decides it - THE ROW IS THEN INVISIBLE TO THIS COMMAND FOR
EVER. Its stored text no longer equals its listing join, so every later run
files it as `full`, "left untouched", and asks nothing. A posting that still has
no advert body would have been permanently removed from the population of the
only tool built to recover it, and from any audit that looks for listing-only
text. That is the silence this module exists to prevent, arrived at by writing.

So "holds more" is decided against the returned posting's OWN title and
location, not only against what is stored: the two differ exactly when a body
was appended. The row files as "still no advert", nothing is written, and it is
asked again next time - which is right, because a document with no description
today may carry one tomorrow.

SmartRecruiters needs none of this, and that was checked rather than assumed:
its `_detail` returns `(text, status)` and nothing else (`smartrecruiters.py:151-152`),
so the location in its text comes only from the listing entry and cannot be
substituted. Its returned text can differ from the stored listing join by an
appended body and by nothing else. The comparison is harmless there rather than
load-bearing: `own` omits `_labels(entry)`, which that platform's join
includes, so it can never suppress a real rewrite.

AN UNREADABLE `raw`. A run used to cut `raw` after serialising it, so a cell
written by an older run can be cut mid-value and is then not JSON; the run no longer
cuts, but such a cell can still sit in an old database. Such a row cannot be shown to be
listing-only, and cannot be shown not to be, so it is counted apart and asked
nothing - never folded into a bucket that would claim something about the tenant.
Production has none today. The `if raw` guard in `_entry` is load-bearing:
`json.loads(None)` raises `TypeError`, which `except ValueError` does not catch.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .adapters import ADAPTERS  # the registry object itself, not a copy
from .adapters.smartrecruiters import _labels, _location
from .adapters.workday import NOT_ASKED
from . import runlock
from .db import source_dict
from .labels.engine import RuleEngine, now_iso

ORIGIN = "late-read"

# Workday and SmartRecruiters only. See the module docstring for the other two.
PLATFORMS = ("workday", "smartrecruiters")

# Rows per source, not requests. With three attempts a row (`base.py:54`) this is
# about 450 requests to one tenant, which is said again in the CLI's help and in the
# report, because it is the number the operator is actually choosing.
DEFAULT_LIMIT = 150

# One per row examined. The first FOUR are decided without asking anybody (`full`,
# `unreadable`, `past_limit`, `no_route`); the last five are the buckets, and
# exactly one of them is reached per row asked about.
OUTCOMES = ("full", "unreadable", "past_limit", "no_route",
            "rewritten", "refused", "not_heard", "no_advert", "never_asked")


@dataclass
class Report:
    limit: int = DEFAULT_LIMIT
    examined: int = 0      # rows on these platforms that have a stored text
    full: int = 0          # stored text holds more than the listing: left untouched
    unreadable: int = 0    # raw will not parse: not examinable either way
    past_limit: int = 0    # listing-only, left for a later run by --limit
    no_route: int = 0      # listing-only, but the source has nothing to ask through
    rewritten: int = 0     # the advert was read (written only with apply)
    refused: int = 0       # final 429
    not_heard: int = 0     # no status at all, or a 5xx on the last attempt
    no_advert: int = 0     # they answered, and the answer held no advert
    never_asked: int = 0   # no externalPath: there is no advert, and never will be
    written: int = 0       # rows the guarded UPDATE really changed
    flips: list = field(default_factory=list)
    # Seen through one of these platforms, but the FIRST sighting is another
    # adapter's: not examinable, and counted so it is not silent.
    unaccounted: list = field(default_factory=list)
    by_platform: dict = field(default_factory=dict)
    # Sources whose adverts were asked for under a profile other than the default,
    # with the line `client()` wrote saying which and the exact string sent. This
    # command does not record a poll, so without this a browser profile would be used
    # here and leave no trace at all.
    identified: list = field(default_factory=list)

    def count(self, platform: str | None, outcome: str) -> None:
        setattr(self, outcome, getattr(self, outcome) + 1)
        per = self.by_platform.setdefault(platform or "unknown",
                                          {k: 0 for k in OUTCOMES})
        per[outcome] += 1

    @property
    def asked(self) -> int:
        """Listing-only rows an advert was actually requested for."""
        return (self.rewritten + self.refused + self.not_heard
                + self.no_advert + self.never_asked)

    @property
    def thin(self) -> int:
        """Listing-only rows found, asked about or not."""
        return self.asked + self.past_limit + self.no_route


def _entry(raw: str | None) -> dict | None:
    """The listing entry the posting was created from. None when `raw` cannot be read.

    The `if raw` guard is not tidiness: `json.loads(None)` raises `TypeError`, which
    `except ValueError` does not catch. `isinstance` for the reason the adapters now
    check it (`workday.py:336-344`): a `raw` that parses to a list has no `.get`, and
    in bulk one such row would abort the whole command.
    """
    try:
        job = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(job, dict):
        return None
    return job


def listing_text(platform: str, entry: dict) -> str:
    """The text the listing row alone produces, as that adapter's `_read_entry` does.

    This is the SELECTION criterion, and it is a comparison - never a source of text.
    It decides only which rows are asked about; every text this command ever WRITES
    comes from `_read_entry` and from nowhere else. So if this join drifted from the
    adapter's, the command would select the wrong rows - visibly, as a candidate
    count that falls to zero - and could not write a wrong text, because it does not
    produce one. That is why the duplication here is acceptable where duplicating the
    platform key would not have been.

    It is pinned to the adapters by test_reread.py rather than left to inspection:
    SmartRecruiters' two non-trivial parts are the adapter's own `_location` and
    `_labels`, imported, and the joins are asserted equal to what `_read_entry`
    really returns for a listing-only read.
    """
    if platform == "workday":
        # workday.py:270-272, 292
        parts = [(entry.get("title") or "").strip(), entry.get("locationsText")]
    elif platform == "smartrecruiters":
        # smartrecruiters.py:131-133, 146
        parts = [(entry.get("name") or "").strip(),
                 _location(entry.get("location")), _labels(entry)]
    else:
        # Reached only by adding a platform to PLATFORMS and not here. Loud, because
        # falling through to another platform's join would select the wrong rows.
        raise ValueError(f"no listing join for platform '{platform}'")
    # AND IF YOU ADD ONE HERE, read `own` in `reread()` too. It reconstructs title and
    # location from the posting the adapter returned, and that is what tells a body
    # apart from a location the detail document merely corrected. For a platform whose
    # join has MORE parts than those two, `own` would under-approximate the join and a
    # substituted location would be filed as a rewrite again - the defect this comment
    # outlives. Today Workday's join is exactly those two parts and SmartRecruiters'
    # adapter cannot substitute a location at all; neither will stay true by itself.
    # No test can catch it without changing an adapter, which is why it is written here
    # rather than asserted somewhere.
    return " \n".join(p for p in parts if p)


def _route(source: dict) -> bool:
    """Whether this source still carries what its adapter needs to ask for an advert.

    A watchlist edit can leave a source without the endpoint or identifier the
    postings already stored were collected through. `fetch` raises for that case and
    fails one poll; here it would be an uncaught `AttributeError` part-way through a
    command that has already read fifty adverts, so the rows are counted and said.
    """
    if source["platform"] == "workday":
        return bool(source.get("endpoint"))
    return bool(source.get("identifier"))


def _read(adapter, client, source: dict, entry: dict, key: str, url: str | None):
    """The posting and the final status of its advert, through the adapter's formula.

    `key` and `url` are read out of the database - `sighting.platform_key` of the
    posting's first sighting, and `posting.url` - and never re-derived from `entry`.
    That is the duplication `workday.py:264-267` warns about, the only one that could
    attribute a re-read advert to a different posting than the one asked about, and
    it is avoided entirely rather than justified.

    What IS duplicated is Workday's one-line `base`. It cannot be extracted, because
    the adapters are settled and reviewed and this command may not change them; and
    it is the acceptable half of the pair, because it decides only which host the
    request goes to. A drift there makes the request miss - loudly, as a 404 or a
    connection error filed against that row - where a drift in the key would attach
    the right text to the wrong posting and say nothing.
    """
    if source["platform"] == "workday":
        base = source["endpoint"].rsplit("/jobs", 1)[0]       # workday.py:75
        return adapter._read_entry(client, base, entry, key, url)
    return adapter._read_entry(client, source["identifier"], entry, key)


def _bucket(status: int | None, holds_more: bool) -> str:
    """Which bucket a re-read row belongs in. See the module docstring for why.

    `NOT_ASKED` first, before any comparison against a real status, as
    `workday.py:54-58` requires. Note what the alternative looks like: -1 is not 429
    and is not in `range(500, 600)`, so a chain that compared first would file it as
    "still no advert" - a claim that the tenant answered, about a row where nothing
    was sent.
    """
    if holds_more:
        # Decided first, and unreachable for NOT_ASKED: no request was made, so the
        # text is the listing join exactly.
        return "rewritten"
    if status == NOT_ASKED:
        return "never_asked"
    if status == 429:
        return "refused"
    if status is None or 500 <= status <= 599:
        return "not_heard"
    return "no_advert"


def _verdict(engine: RuleEngine, profile, text: str, title: str | None,
             location: str | None) -> tuple[bool, tuple, tuple]:
    """`workable` and the blocking reasons, decided exactly as `label_posting` does.

    Named calls, not a second labelling formula: `RuleEngine.apply`
    (`labels/engine.py:116`), then `labels_for` (`profile.py:291`), `track_label`
    (`:341`) and `blocked_by` (`:362`), in that order, all four pure and all four
    under `label_posting`'s own guard (`run.py:327`).

    The guard mirrors `label_posting` and is DELIBERATELY REDUNDANT for this
    verdict. It is worth saying which, because the brief this was built from
    claimed that without it "every row would look like a flip", and that is
    false: a flip comes from `blocked_by`, which returns [] whenever
    `exclude_if` is empty (`profile.py:368-369`), and a non-empty `exclude_if`
    forces `configured` True (`profile.py:107-108`) - so blocking non-empty
    implies configured, and the guard cannot change this verdict. Measured:
    dropping it leaves the whole suite green, and a profile of
    `{"tracks": {"require_match": True}}` gives `configured` False,
    `exclude_if` [] and `blocked_by` [] - `track_label` does return
    `no-target-track`, and `blocked_by` discards it.

    So NO MUTATION CAN DEFEND THIS LINE and none should be expected. It stays
    because it is the same guard `label_posting` applies, and this function
    exists to decide exactly as that one does; if `blocked_by` ever stopped
    short-circuiting on an empty `exclude_if`, it would start to matter.

    Skills are excluded. This project shows a skills difference and never judges on
    it, so a change there is not a flip.
    """
    labels = engine.apply(text, title=title)
    blocking: list = []
    if profile is not None and profile.configured:
        labels = labels + profile.labels_for(title, location)
        track = profile.track_label(labels)
        if track is not None:
            labels = labels + [track]
        blocking = profile.blocked_by(labels)
    # `workable` is whether `blocked_by` is empty, as `profile.is_workable` reads it
    # (`profile.py:385`). The ids are what makes a flip reportable; the explains are
    # what the operator reads.
    return (not blocking, tuple(l.rule_id for l in blocking),
            tuple(l.explain for l in blocking))


def reread(conn, config, apply: bool = False,
           limit: int = DEFAULT_LIMIT) -> Report:
    """Re-read every listing-only advert, at most `limit` rows per source.

    `limit` counts ROWS, not requests. Each row can cost three attempts.
    """
    report = Report(limit=limit)
    marks = ",".join("?" * len(PLATFORMS))
    # The platform is the one of the posting's FIRST sighting - the item that created
    # the posting is the one whose `raw` was stored (`backfill.py:11-14`) - and the
    # collapsing `WITH first AS (...)` is copied from `backfill.py:65-74` rather than
    # rewritten as a join. A plain join on `sighting` DUPLICATES: 276 postings carry
    # several sightings in their first run, one source under 2 to 20 platform keys,
    # so an uncollapsed join would silently inflate every count in this report and
    # ask one tenant for the same advert up to twenty times.
    #
    # `JOIN posting_text`, not LEFT JOIN: a posting with no stored text row is not
    # this command's business at all, and must never be INSERTed one.
    rows = conn.execute(
        f"""WITH first AS (SELECT posting_id, min(id) AS id FROM sighting
                           GROUP BY posting_id)
            SELECT p.id, p.title, p.location, p.url, p.raw,
                   t.text AS stored_text, s.platform_key, src.id AS source_id
            FROM posting p
            JOIN posting_text t ON t.posting_id = p.id
            JOIN first f ON f.posting_id = p.id
            JOIN sighting s ON s.id = f.id
            JOIN source src ON src.id = s.source_id
            WHERE src.platform IN ({marks})
            ORDER BY p.id""", PLATFORMS).fetchall()

    # The rows this command cannot examine and must account for anyway.
    #
    # Reconcile rule 2 (`run.py:249-260`) merges a posting seen through one
    # of these platforms with one seen through another adapter at the same
    # employer, and `posting_text` is written only when the posting is NEW
    # (`run.py:509`) - so the FIRST sighting owns the stored `raw` AND the
    # stored text. When that first sighting is another adapter's, the raw
    # here is that adapter's shape, there is no listing row to compare,
    # and the row is excluded from the SELECT above. Correctly - but it
    # would then appear in NO counter at all, not even `examined`.
    #
    # That matters because the two ways of counting this population differ.
    # An operator counting "postings with a listing-only text on source 39"
    # counts by SIGHTING; this command selects by FIRST sighting. A row
    # that is in the first set and not the second would otherwise go
    # missing between the two totals with nothing saying so, and for a
    # command whose whole point is that a row nobody can account for is
    # the silence to prevent, that is the wrong place to be quiet. They
    # cannot be classified, but they can be counted and named.
    report.unaccounted = [
        {"posting_id": r["id"], "title": r["title"],
         "first_platform": r["platform"]}
        for r in conn.execute(
            f"""WITH first AS (SELECT posting_id, min(id) AS id FROM sighting
                               GROUP BY posting_id)
                SELECT p.id, p.title, src.platform
                FROM posting p
                JOIN posting_text t ON t.posting_id = p.id
                JOIN first f ON f.posting_id = p.id
                JOIN sighting s ON s.id = f.id
                JOIN source src ON src.id = s.source_id
                WHERE src.platform NOT IN ({marks})
                  AND EXISTS (SELECT 1 FROM sighting s2
                              JOIN source src2 ON src2.id = s2.source_id
                              WHERE s2.posting_id = p.id
                                AND src2.platform IN ({marks}))
                ORDER BY p.id""", PLATFORMS + PLATFORMS).fetchall()]

    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(row["source_id"], []).append(row)

    rewritten: list[tuple] = []
    for source_id, group in grouped.items():
        source = source_dict(conn.execute(
            "SELECT * FROM source WHERE id=?", (source_id,)).fetchone())
        platform = source["platform"]

        # Every candidate is found before anything is asked, so that `--limit` caps
        # the requests rather than the rows walked past.
        candidates = []
        for row in group:
            report.examined += 1
            entry = _entry(row["raw"])
            if entry is None:
                report.count(platform, "unreadable")
            elif row["stored_text"] != listing_text(platform, entry):
                report.count(platform, "full")
            elif len(candidates) >= limit:
                report.count(platform, "past_limit")
            else:
                candidates.append((row, entry))

        if not candidates:
            continue
        adapter_cls = ADAPTERS.get(platform)
        if adapter_cls is None or not _route(source):
            for row, _entry_unused in candidates:
                report.count(platform, "no_route")
            continue

        adapter = adapter_cls()
        adapter.on_request = runlock.tick   # each request refreshes the run lock
        # The fifth place a client is built, and the only one outside a `fetch`, so
        # the identity is chosen here: the same profile the source's polls use. An
        # unknown name raises, which stops the command before anything is written.
        adapter.identify(source)
        with adapter.client() as client:
            for row, entry in candidates:
                posting, status = _read(adapter, client, source, entry,
                                        row["platform_key"], row["url"])
                # Compared against the returned posting's OWN listing parts
                # as well as against what is stored, and that second half
                # is the whole of it: a Workday detail document that carries
                # a real place but an EMPTY `jobDescription` substitutes the
                # listing's "2 Locations" (`workday.py:281-283`), so the
                # text changes although no advert was read. See the module
                # docstring: filing that as a rewrite would write the row,
                # stop it ever equalling its listing join again, and remove
                # it from this command's population for good.
                own = " \n".join(x for x in [posting.title, posting.location] if x)
                holds_more = (posting.text != row["stored_text"]
                              and posting.text != own)
                report.count(platform, _bucket(status, holds_more))
                if holds_more:
                    rewritten.append((row, posting.text))
        if adapter.identity_note:
            report.identified.append({"source_id": source_id, "platform": platform,
                                      "identifier": source.get("identifier"),
                                      "note": adapter.identity_note})

    # Judged whether or not anything is written, so the dry run says what a rewrite
    # would change. In memory only: no label row is touched, and `label_posting`
    # (`run.py:303`) is not called - it writes `label` rows and `posting.is_pipeline`.
    if rewritten:
        engine = RuleEngine(config.rules)
        profile = config.profile
        for row, new_text in rewritten:
            before = _verdict(engine, profile, row["stored_text"], row["title"],
                              row["location"])
            after = _verdict(engine, profile, new_text, row["title"], row["location"])
            if before[:2] != after[:2]:
                report.flips.append({
                    "posting_id": row["id"], "title": row["title"],
                    "was_workable": before[0], "now_workable": after[0],
                    "gained": [r for r in after[1] if r not in before[1]],
                    "lost": [r for r in before[1] if r not in after[1]],
                    "reasons": list(after[2]),
                })

    if apply and rewritten:
        stamp = now_iso()
        for row, new_text in rewritten:
            # The old text as the guard, and it is not decoration: it makes the write
            # a no-op if anything changed this row between the SELECT above and here.
            # One statement at a time rather than executemany, so that a guard that
            # refused is a number the report can print instead of a silence.
            cur = conn.execute(
                "UPDATE posting_text SET text=?, origin=?, stored_at=? "
                "WHERE posting_id=? AND text=?",
                (new_text, ORIGIN, stamp, row["id"], row["stored_text"]))
            report.written += cur.rowcount
        conn.commit()
    return report
