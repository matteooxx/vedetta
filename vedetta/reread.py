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

The text is read through the adapter's own `_read_entry` (`workday.py:213`,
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

"Rewritten" is decided first, by whether the re-read text still equals the listing
join. A non-200 carries no text, so no row can land in two buckets. Everything else
is decided by the FINAL status:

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
  (`base.py:40-48`);
* cutting the other way, a 429 with a usable `Retry-After` on all three attempts
  ends as a final 429 and files as "still refused", although it was throttled three
  times and never refused.

The status rule cannot tell those apart. That is the price of deciding on the status
alone, and it is the accepted price: two designs that tried to do better were both
wrong - one classified by `self.refusals`, which is empty whenever the last attempt
is the 429 (`base.py:286-289`), and one treated a missing status as a refusal, which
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

AN UNREADABLE `raw`. `raw` is stored `json.dumps(...)[:200000]` (`run.py:278`), so it
can be cut mid-value and is then not JSON. Such a row cannot be shown to be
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
from .db import source_dict
from .labels.engine import RuleEngine, now_iso

ORIGIN = "late-read"

# Workday and SmartRecruiters only. See the module docstring for the other two.
PLATFORMS = ("workday", "smartrecruiters")

# Rows per source, not requests. With three attempts a row (`base.py:54`) this is
# about 450 requests to one tenant, which is said again in the CLI's help and in the
# report, because it is the number the operator is actually choosing.
DEFAULT_LIMIT = 150

# One per row examined. The first three are decided without asking anybody; the last
# five are the buckets, and exactly one of them is reached per row asked about.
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
    by_platform: dict = field(default_factory=dict)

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
    check it (`workday.py:312-320`): a `raw` that parses to a list has no `.get`, and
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
        # workday.py:245-248, 268
        parts = [(entry.get("title") or "").strip(), entry.get("locationsText")]
    elif platform == "smartrecruiters":
        # smartrecruiters.py:131-133, 146
        parts = [(entry.get("name") or "").strip(),
                 _location(entry.get("location")), _labels(entry)]
    else:
        # Reached only by adding a platform to PLATFORMS and not here. Loud, because
        # falling through to another platform's join would select the wrong rows.
        raise ValueError(f"no listing join for platform '{platform}'")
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
    That is the duplication `workday.py:240-243` warns about, the only one that could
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

    WITHOUT that guard an unconfigured profile would contribute labels in memory
    that the stored verdict never had, and every single row would look like a flip.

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
    # The platform is the one of the posting's FIRST sighting - the item that created
    # the posting is the one whose `raw` was stored (`backfill.py:11-14`) - and the
    # collapsing `WITH first AS (...)` is copied from `backfill.py:64-73` rather than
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
            WHERE src.platform IN ({','.join('?' * len(PLATFORMS))})
            ORDER BY p.id""", PLATFORMS).fetchall()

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
        with adapter.client() as client:
            for row, entry in candidates:
                posting, status = _read(adapter, client, source, entry,
                                        row["platform_key"], row["url"])
                holds_more = posting.text != row["stored_text"]
                report.count(platform, _bucket(status, holds_more))
                if holds_more:
                    rewritten.append((row, posting.text))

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
