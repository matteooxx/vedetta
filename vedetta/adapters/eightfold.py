"""Eightfold adapter.

The board answers at `https://<tenant>.eightfold.ai`, and two JSON endpoints under it
are read, both GET and both wrapped in the same envelope,
`{"status", "error", "data", "metadata"}`:

* the listing, `/api/pcsx/search?domain=<domain>&start=<n>`, ten positions a page
  whatever is asked for, newest first, with the board's `count`;
* one position, `/api/pcsx/position_details?position_id=<id>&domain=<domain>`, which
  repeats the listing fields and adds `jobDescription`, the advert as HTML.

`domain` is the employer's own domain as the board knows it, and the board will not
answer without it: none is a 422, one without a dot a 404. It cannot be derived from
anything else the source records, so it is a parameter of its own.

Shaped like the Workday adapter: the WHOLE listing is paged on every poll, a posting
already recorded is re-sighted from the listing alone, and one detail is read per new
posting within the detail budget - past it the posting is deferred and the poll is
partial. The location filter of the listing is not used: it was measured unreliable,
and a filter that drops postings is a board that looks smaller than it is.

What this adapter knows of the platform is one set of read-only measurements and one
trial against the real board (2026-12-09): whatever they did not show is read
conservatively, and each such place says so.
"""
from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from .base import TRACE_PREFIX, Adapter, AdapterError, RawPosting
from .workday import _plain, _tolerable

PAGE = 10             # the server's page, whatever is asked for
# Each request starts two positions before the previous page ended. The overlap is
# what lets a page prove it joins what was read (`_list`); two rather than one, so a
# view one posting richer or poorer still links. It costs a quarter more requests than
# pages of ten end to end: about 260 for the 2,080 positions measured.
STEP = 8
# An unlinked page is asked again this much earlier - half a page - at most this many
# times: twenty positions back, a view about two pages richer than the one read.
BACK_OFF = 5
MAX_BACK_OFFS = 4
# The poorest view of the last this-many answers is the one the step is measured in.
# Recent, not of the whole walk: once the views agree again the walk goes back to
# full steps, and a poorer view that comes back is caught by the link check.
RECENT = 4
# How many times the top of the listing is asked again at the end of a walk that
# never read it on an answer with the largest count (`_list`). With such answers a
# share p of requests, the chance none is met at the top is (1-p)^(1+TOP_AGAIN) - the
# walk's first page and the re-asks - and each miss with an open posting on record
# unseen (any closure) makes the poll SHORT: at p 0.3 about 24 polls in 100 with 3, 3 to 4
# with 8, at the cost of under one request on average.
TOP_AGAIN = 8
# Listing requests per poll, back-offs included: the 260 of a steady walk of the
# measured board, with room for the views to alternate on every request.
MAX_REQUESTS = 700
# Between two listing pages and after every detail. 1.5 s was the value measured first:
# five requests 1.5 s apart all answered 200 (2026-12-08). Two polls of the board on
# 2026-12-17, by day, one at each pace: at 1.5 s, 281 listing requests in 9 min 0 s
# (about 1.92 s each, an answer taking about 0.35 s); at 1.0 s, 259 in 6 min 0 s and 150
# details, 589 s in all, all 409 answers 200, none a 429. One trial at 1.0 s, by day;
# faster than that was never tried, so it is not assumed.
POLITE_DELAY = 1.0
# The first request of a new connection was answered 429 - 22 bytes of HTML, no
# Retry-After, no cf-mitigated - and the same request 200 three to six seconds later.
# The upper end of that, before the one extra try `base.retrying` then allows.
FIRST_429_WAIT = 6.0
# The board serves its listing as a snapshot replaced every ten minutes (measured
# 2026-12-16): from the switch on, every answer carries the new snapshot's `count`. The
# walk takes this many answers in a row carrying one `count` that no earlier answer of
# the walk carried as a switch, and reads the listing again from the top (`_list`).
# Stale answers deep in a walk were measured one or two at a time (2026-12-09: one, and
# two near the 180th answer); the twelve stale answers of that day were the walk's first
# twelve, which cannot be a switch, nothing having come before them. Sixteen is well
# above two. It also sits above the 14 that the stand-ins of `tests/test_eightfold.py`
# need to keep their outcomes, where views change for good on small boards (2026-12-17).
# 16 answers take about 22 s at POLITE_DELAY 1.0 s; a switch met in a walk's last 16
# answers is not restarted on.
SWITCH_RUN = 16
# How many runs of one `count` the `walk:` trace spells out per walk (`_runs`): copies
# answering in turn would otherwise write one run per answer, hundreds into one note.
TRACE_RUNS = 8

# One DNS label: the tenant becomes `<tenant>.eightfold.ai` and nothing else.
_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.I | re.ASCII)
# A host name with at least one dot - a domain without one was measured as a 404 -
# and no scheme, port, path, query or user part to smuggle into the request.
_DOMAIN = re.compile(
    r"^(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}\Z",
    re.I | re.ASCII)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
# What a platform error message may cost a note or an error line.
MESSAGE_CAP = 200
# `postedTs` outside these bounds is not a date this adapter will state.
_EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)


class EightfoldAdapter(Adapter):
    platform = "eightfold"
    params = Adapter.params | frozenset({"domain"})
    ask_again_after_bare_429 = FIRST_429_WAIT

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._walks: list[list[int]] = []
        self._waits: list[float] = []

    def fetch(self, source: dict, known_keys: set[str] | None = None,
              detail_budget: int | None = None,
              progress=None) -> list[RawPosting]:
        self.identify(source)
        base, domain = _where(source)
        known = known_keys or set()
        # What the poll's `walk:` trace says (`_walk_trace`), gathered as it goes:
        # the `count` of every listing answer, walk by walk, and every retry wait.
        self._walks, self._waits = [], []
        began, listed, spent = time.monotonic(), None, 0
        try:
            with self.client() as client:
                if progress is not None:
                    progress(0, None, "listing postings")
                positions, keyless = self._list(client, base, domain, progress, known)
                listed = time.monotonic()
                out: list[RawPosting] = []
                to_read = sum(1 for p in positions if _key(p) not in known)
                for entry in positions:
                    key = _key(entry)
                    url = _url(base, entry.get("positionUrl"))
                    if key in known:
                        out.append(RawPosting(platform_key=key, title="", url=url,
                                              resighting=True))
                        continue
                    # Past the budget a new posting is left out and declared, never
                    # recorded from the listing alone - as on Workday, and for its
                    # reasons: a listing-only text is judged on a title, and the
                    # posting is not new again when its advert is read on a later poll.
                    if detail_budget is not None and spent >= detail_budget:
                        self.deferred(url or key, detail_budget)
                        continue
                    spent += 1
                    posting, _status = self._read_entry(client, base, domain, entry,
                                                        key, url)
                    out.append(posting)
                    if progress is not None:
                        progress(spent, to_read, "adverts read")
            if keyless:
                if not positions:
                    raise AdapterError(
                        f"all {keyless} postings came without an 'id', the only thing "
                        f"this adapter takes a key from - the response has changed "
                        f"shape")
                # `incomplete`: the listing returned is shorter than the board, and a
                # posting recorded earlier that comes keyless today must not be closed.
                self.note(f"{keyless} "
                          f"{'posting came' if keyless == 1 else 'postings came'}"
                          f" without an 'id' and not recorded: without it there is no "
                          f"key to record a posting under", incomplete=True)
            return out
        finally:
            # On every way out, a failed poll included: its trace is the account of
            # how far it got. Never a note: notes reach the email (`base.with_trace`).
            self.trace = self._walk_trace(began, listed, spent)

    def _waited(self, seconds: float) -> None:
        self._waits.append(seconds)

    def _walk_trace(self, began: float, listed: float | None, adverts: int) -> str:
        """How the poll went, in one line kept apart from the notes (`Adapter.trace`):
        what a scheduled run, which records nothing per request, explains itself with.

        Facts only, each counted where it happens. The listing pages read, split at
        the restart when there was one: one per answer the walk used, each with its
        `count`, so a request asked again after a retry is one page, and one whose
        answer raised is none (the poll's error says it). The counts in the order
        they came, a run of one count as `count xN`, walk by walk. The waits
        `retrying` made, summed from what it asked of `sleep`; a wait that is not a
        finite number (`Retry-After: nan`, which `sleep` refuses) is counted and left
        out of the sum, so the trace cannot raise in `fetch`'s `finally` and replace
        the poll's own error. The seconds of the listing and of the adverts read
        after it, each including any wait in it. It never names a switch it did not
        restart on: a run shorter than `SWITCH_RUN` cannot be told from stale
        answers, and the last run is printed as it was."""
        now = time.monotonic()
        listing = (now if listed is None else listed) - began
        reading = 0.0 if listed is None else now - listed
        asked = [len(counts) for counts in self._walks]
        split = (f" ({asked[0]} before the restart, {asked[1]} after)"
                 if len(asked) == 2 else "")
        counts = " then ".join(_runs(c) for c in self._walks) or "none"
        waits = len(self._waits)
        waited = sum(w for w in self._waits if math.isfinite(w))
        pages = sum(asked)
        return (f"{TRACE_PREFIX}{pages} listing page{'' if pages == 1 else 's'} read"
                f"{split} in {round(listing)} s | counts {counts} | {waits} retry "
                f"wait{'' if waits == 1 else 's'}, {round(waited)} s | "
                f"{adverts} advert{'' if adverts == 1 else 's'} read in "
                f"{round(reading)} s")

    # -------------------------------------------------------------------- listing
    def _list(self, client: httpx.Client, base: str, domain: str,
              progress, known: set[str] = frozenset(), asked: int = 0,
              restart: bool = True, carried: tuple[int, ...] = (),
              kept: dict[str, dict] | None = None) -> tuple[list[dict], int]:
        """Every keyed position once, in the board's order, and the keyless count.

        **What the walk has to survive.** The board's answers lag minutes behind its
        changes: after a posting is added or taken down, some answers still come from
        a copy of the list as it was, interleaved with answers from the current one,
        each with its own `count` (N, then N+k, then N...). The copies differ wherever
        the change was - measured at the top (four added) and mid-list (three taken
        down). A walk by fixed offsets loses up to k positions below the change each
        time the answers go from the longer copy to the shorter. A posting removed
        from the part already read pulls the list up the same way. So the walk is
        anchored on ids, not on offsets:

        * each request starts two positions before the furthest point read, so pages
          overlap. That point is counted in the poorest view of the last `RECENT`
          answers: a copy with k more postings above the page holds the same entry k
          places lower, so a start that links in the shorter copy links in the longer
          one too; where the k sit below the page the correction only makes pages
          overlap more;
        * a page after the first is **linked** when its first keyed entry has already
          been read. The list is newest first and the copies agree on the order of the
          postings they share, so a linked page leaves nothing unread, among the
          postings every copy holds, between what was read and what it adds.
          Keyless entries before that first keyed one are skipped over: they cannot
          link, and they are counted, never recorded. A page at start 0 is linked by
          definition - nothing comes before it;
        * a page that is not linked came from a view shifted up against what was read,
          or the list moved behind the read point: the walk steps back `BACK_OFF` and
          asks again, at most `MAX_BACK_OFFS` times. A page that still cannot be linked
          is said in one note, makes the poll partial, and the walk goes on from it;
        * a page that gains nothing where the walk stands means a view richer by a page
          or more answered: the walk steps on, by turns by one posting more than that
          view needs and by a whole step, so that no rhythm of views holds it still.
          Past `MAX_REQUESTS` it stops, says so, and the poll is partial.

        Measured against stand-ins at the observed size: about 260 requests for a
        board whose views agree, about 350 when two views 4 apart answer at random.
        Measured on the real board (2026-12-09): 267 listing requests for 2,120
        postings, first reading and daily poll alike.

        **A switch of snapshot.** Measured 2026-12-16 around the daily run, the board's
        `count` and first page changed only at multiples of ten minutes and held in
        between: it serves a snapshot replaced every ten minutes, and no old and new
        answers were seen interleaved at that hour. A walk of some 260 requests often
        crosses a switch; postings taken down at it then look like a fuller view's top,
        and the poll ended SHORT. So when `SWITCH_RUN` answers in a row carry one
        `count` that no earlier answer of this walk carried (`_switched`), the walk is
        dropped and the listing is read again from the top, once, on the new snapshot,
        if `MAX_REQUESTS` leaves any; the requests already spent count toward it. Two
        things of the dropped walk are carried (`_restart`): its tops - the counts it
        read at start 0 - and the open postings on record it read, `kept`. The kept
        ones count as seen in the checks of the walk read again and are returned after
        its own, re-sighted: never read as new, never closed by this poll, never
        counted against `count`. So a posting the board took off and put back while the
        walk was read again, which the dropped walk had read, is not closed; nor, by
        this poll, is one taken down at the switch which the dropped walk had read: it
        stays open as long as some answer still holds it, as with the code before.
        Postings not on record that only the dropped walk read are left for the next
        poll. The count must be new, not merely different: copies answering in turn give
        a count seen before, and a stale page deep in the walk is one answer, not a run;
        both stay with the rules above. The walk read again does not restart: a second
        switch during it is met by the rules every walk has, the kept postings counted
        as seen. The rule is checked on the walk's answers, not on the re-asks of the
        top at its end: a switch confirmed only there is not restarted on. The re-asks
        are at most eight, made only while no top read carries the largest count, and
        the first to meet a larger new count reads its top and ends them.

        It assumes the views agree on the ORDER of the postings they share, newest
        first. A posting re-dated to the top during the walk breaks that and can be
        missed, as it can on any offset walk.

        It stops at a linked page shorter than ten - the end of that view, and every
        view ends on the same postings - or when the next start is past the largest
        `count` seen. The distinct ids are compared with the SMALLEST `count` seen: a
        whole walk collects at least the poorer view, so it cannot fall short of that,
        while comparing with the larger would call every walk that began on the poorer
        view short by k.
        """
        seen: dict[str, dict] = {}
        clashed: set[str] = set()
        keyless = 0
        start = 0
        counts: list[int] = []
        self._walks.append(counts)          # the trace's, read when the poll ends
        unlinked: list[int] = []
        # The furthest position read, counted in the poorest view seen so far, and
        # that view's count when it was worked out (see the step below).
        reach, reach_floor = -1, None
        stalls = 0
        # The `count` of every answer at start 0 that was read: the top of each view.
        # A walk read again after a switch starts with the dropped walk's (`carried`):
        # a copy whose top that walk read, answering again now - a stale copy, as in
        # the rhythm of 2026-12-09 - needs no re-ask of the top, as it needed none
        # before (without them that rhythm ended SHORT). What that top held is not lost
        # with the walk: the open postings on record the dropped walk read are `kept`
        # (`_restart`), and the top's check below counts them as seen. A carried count
        # stands for a top read, so a posting put at the top of such a copy after the
        # dropped walk read it, and not on record, is left for the next poll.
        tops: list[int] = list(carried)
        kept = kept or {}
        # What tells a position without an id read twice (`_absorb`): each one read,
        # as (the keyed entry before it on its page, how far after it); and for each
        # keyed entry, the most entries read above it on one page.
        blanks: set[tuple[str, int]] = set()
        above: dict[str, int] = {}
        while True:
            if asked >= MAX_REQUESTS:
                self._said_clashes(clashed)
                self._said_unlinked(unlinked)
                self.note(
                    f"stopped at this adapter's own cap of {MAX_REQUESTS} listing "
                    f"requests ({len(seen)} postings read, the board declaring "
                    f"{max(counts)}) - not a fault and not the whole board either, "
                    f"so the {len(seen)} returned are used and nothing is closed from "
                    f"this poll; raise MAX_REQUESTS to read the rest", incomplete=True)
                return list(seen.values()), _bounded(keyless, counts, seen)
            page, declared = self._page(client, base, domain, start, asked)
            asked += 1
            counts.append(declared)
            inside_run = None
            if asked > 1 and not _linked(page, start, seen) and keyless and (
                    _key(page[0]) is None if page else False):
                # The page begins inside a run of positions without an id: no page
                # that starts in the run can show it joins, and stepping back links
                # on pages that gain nothing, for ever. Taken as it is. Safe because
                # positions without an id were already counted, and they make the
                # poll partial whatever is read: nothing is closed on it. Its keyless
                # entries are counted from where the walk had read to - known only
                # while every answer declared one count; else all of them, again.
                inside_run = (max(0, reach + (declared - reach_floor) - start + 1)
                              if min(counts) == max(counts) else 0)
            elif asked > 1 and not _linked(page, start, seen):
                tried = start
                for _ in range(MAX_BACK_OFFS):
                    if tried == 0 or asked >= MAX_REQUESTS:
                        break
                    tried = max(0, tried - BACK_OFF)
                    page, declared = self._page(client, base, domain, tried, asked)
                    asked += 1
                    counts.append(declared)
                    if _linked(page, tried, seen):
                        break
                if not _linked(page, tried, seen):
                    unlinked.append(tried)
                start = tried
            if restart and asked < MAX_REQUESTS and _switched(counts):
                return self._restart(client, base, domain, progress, known, asked,
                                     tops, seen)
            keyless += self._absorb(page, seen, clashed, blanks, above, inside_run, declared)
            if start == 0:
                tops.append(declared)
            if progress is not None:
                progress(len(seen), max(counts), "postings listed")
            if len(page) < PAGE:
                break
            if start + PAGE >= max(counts):
                if start + PAGE > max(counts):
                    # A full page reaching past every count declared: the board
                    # holds more than it says, so this is not its end.
                    self.note(f"the listing held postings past the {max(counts)} "
                              f"the board declares, so the walk may have stopped "
                              f"before its end; nothing is closed from this poll",
                              incomplete=True)
                break
            # Where this page ended, moved into the poorest view seen: a view with
            # more postings at the top holds the same entry that many places lower.
            if reach_floor is not None:
                reach -= reach_floor - min(counts[-RECENT:])
            reach_floor = min(counts[-RECENT:])
            ended = start + len(page) - 1 - (declared - reach_floor)
            if ended > reach:
                # Next from two before that end, in the poorest view's terms. A gain
                # of less than half a step still counts as a stall (below).
                stalls = 0 if ended - reach >= STEP // 2 else stalls
                reach = ended
                start = max(0, reach - (PAGE - STEP) + 1)
            elif start != max(0, reach - (PAGE - STEP) + 1):
                # Nothing gained by a page asked elsewhere - a step back: ask where
                # the walk stands.
                start = max(0, reach - (PAGE - STEP) + 1)
            else:
                # Nothing gained where the walk stands: a view richer than a page
                # answered. Step on, or the walk would stand still - by turns just
                # far enough for that view to gain one posting while the poorer one
                # still links, and a whole step in its own terms - so that no fixed
                # rhythm of the two views can hold the walk in one place.
                stalls += 1
                richer = declared - reach_floor
                start += max(1, richer - STEP + 1) if stalls % 2 else STEP
        # An answer with a larger count than any read at start 0 may hold, at its top,
        # new postings the walk never saw; one of them recorded earlier would be closed
        # by an `ok` poll. So the top is asked again, a few times, until an answer
        # carries the largest count. The larger count may instead be a stale copy still
        # holding postings taken down further down: the re-asks then find nothing new,
        # those postings are the open ones on record unseen, and the poll is SHORT for
        # nothing (backlog D31).
        for _ in range(TOP_AGAIN):
            if max(tops) >= max(counts):
                break
            page, declared = self._page(client, base, domain, 0, asked)
            asked += 1
            counts.append(declared)
            tops.append(declared)
            # The top of an answer with the largest count, never read before: its
            # keyless entries above the first entry already read are new, and `_absorb`
            # counts them.
            keyless += self._absorb(page, seen, clashed, blanks, above, None, declared)
        if max(tops) < max(counts) or max(counts) - min(counts) > PAGE:
            # Still not read - or the fuller view is richer than one page, so its top
            # page does not hold all of what it alone has. Only a posting recorded
            # earlier, still open, and not read now is at stake; with none, the poll
            # is whole. A closed posting is not: an `ok` poll cannot close it again.
            # Until 2026-12-15 closed ones were counted too (`known`), so after the
            # first closures the escape could never fire, and over half the number said
            # was closed postings (measured, production run 96: 204 of 371 were closed;
            # 167 were open). Open postings gone from the board are still counted, so
            # this alone is not expected to end the daily SHORT (backlog D31). A SHORT
            # poll closes nothing for that employer, so open postings gone from the
            # board accumulate until the next whole poll (167 in run 96, above the 41 to
            # 113 newly absent in any single day): the count is not a day's. `open_keys`
            # None, not given: every known key, as before.
            on_record = known if self.open_keys is None else self.open_keys
            missing = sorted(set(on_record) - set(seen) - set(kept))
            if missing:
                self.note(
                    f"the top of the board's fullest view ({max(counts)} postings) "
                    f"could not be read in full, and {len(missing)} posting(s) on "
                    f"record were not seen; the newest may be among them, so nothing "
                    f"is closed from this poll", incomplete=True)
        self._said_clashes(clashed)
        self._said_unlinked(unlinked)
        keyless = _bounded(keyless, counts, seen)
        found = len(seen) + keyless
        count = min(counts)
        if found < count:
            short = count - found
            if short <= _tolerable(count):
                self.note(
                    f"listing was {short} short of its declared {count} postings - "
                    f"consistent with the board changing while it was being read, so "
                    f"the {len(seen)} returned are used and nothing is closed from "
                    f"this poll", incomplete=True)
                return list(seen.values()), keyless
            raise AdapterError(
                f"listing stopped at {found} of {count} postings - pagination is "
                f"incomplete, which is not the same as a small board")
        return list(seen.values()), keyless

    def _restart(self, client: httpx.Client, base: str, domain: str, progress,
                 known: set[str], asked: int, tops: list[int],
                 dropped: dict[str, dict]) -> tuple[list[dict], int]:
        """The walk dropped for a switch of snapshot (`_list`): said, and the listing
        read again from the top, with no further restart. The dropped walk's tops are
        carried, and the open postings on record it read are kept: counted as seen by
        the walk read again and returned after its own, re-sighted - never read as new,
        never closed. Not counted in what the walk read again found against `count`:
        they cannot make a listing that came back short look whole."""
        self.note("the board switched to a new copy of its listing while it was being "
                  "read, so the listing was read again from the top")
        on_record = known if self.open_keys is None else self.open_keys
        kept = {key: entry for key, entry in dropped.items() if key in on_record}
        positions, keyless = self._list(client, base, domain, progress, known, asked,
                                        restart=False, carried=tuple(tops), kept=kept)
        read = {_key(entry) for entry in positions}
        return positions + [entry for key, entry in kept.items()
                            if key not in read], keyless

    def _page(self, client: httpx.Client, base: str, domain: str, start: int,
              asked: int) -> tuple[list, int]:
        """One listing page and the `count` it declared, every check of its shape
        made here. A pause before every request but a poll's first."""
        if asked:
            time.sleep(POLITE_DELAY)
        response = self.retrying(
            lambda: client.get(f"{base}/api/pcsx/search",
                               params={"domain": domain, "start": start}),
            what=f"the listing at start {start}")
        if response.status_code == 404:
            raise AdapterError(
                "listing not found (404) - the tenant or the domain is wrong, "
                "not the employer quiet", http_status=404)
        if response.status_code != 200:
            raise self.status_error(response)
        data = _envelope(response)
        page = data.get("positions")
        if not isinstance(page, list):
            raise AdapterError("response had no 'positions' list")
        declared = data.get("count")
        if isinstance(declared, bool) or not isinstance(declared, int):
            raise AdapterError(
                f"response had no integer 'count' (got {_short(declared)}): "
                f"without it a short listing cannot be told from a small board")
        for entry in page:
            if not isinstance(entry, dict):
                raise AdapterError("a position in the listing was not an object")
        return page, declared

    @staticmethod
    def _absorb(page: list, seen: dict, clashed: set, blanks: set, above: dict,
                inside_run: int | None = None, declared: int | None = None) -> int:
        """Record a page's keyed entries, the first copy kept, and return how many
        keyless entries it adds - each position without an id counted once, however
        many overlapping pages read it.

        Without an id, a position is told by its place among the keyed entries:
        - after a keyed entry on its page: that entry and how far after it, kept in
          `blanks` - read before if that place was;
        - before every keyed entry on its page: read before if an earlier answer
          with the same count held at least that many entries above the first keyed
          one (`above`);
        - on a page with no entry already read, taken inside a run of positions
          without an id: past `inside_run`, the first position past what the walk
          had read.
        Exact on one view, and on copies that differ only above the pages read. Where
        it cannot tell - copies differing inside the pages read or by more than a
        page, postings added or taken down mid-walk - it counts the position again
        rather than not at all: the number may then be above the positions read,
        never below, and a position read is always counted, so the poll stays
        partial."""
        keyed = [i for i, entry in enumerate(page) if _key(entry) is not None]
        linked = any(_key(entry) in seen for entry in page)
        keyless = 0
        anchor = None
        for i, entry in enumerate(page):
            key = _key(entry)
            if key is None:
                if anchor is not None:
                    place = (anchor[0], i - anchor[1])
                    keyless += place not in blanks
                    blanks.add(place)
                elif linked:
                    first = keyed[0]
                    keyless += above.get((_key(page[first]), declared), -1) < first - i
                else:
                    keyless += i >= (inside_run or 0)
                continue
            anchor = (key, i)
            if key not in seen:
                seen[key] = entry
            elif _face(entry) != _face(seen[key]):
                clashed.add(key)
        for i in keyed:
            key = _key(page[i])
            above[(key, declared)] = max(above.get((key, declared), -1), i)
        return keyless

    def _said_unlinked(self, unlinked: list[int]) -> None:
        """Pages the walk could not join to what it had read, in one note."""
        if unlinked:
            self.note(f"{len(unlinked)} listing page(s) could not be linked to what "
                      f"was already read, the first at start {unlinked[0]}: a posting "
                      f"may have been missed between them, so nothing is closed from "
                      f"this poll", incomplete=True)

    def _said_clashes(self, clashed: set[str]) -> None:
        """An id seen twice with another title, place or address. A posting moved by
        the walk comes back the same; one that does not may be an id that no longer
        names one opening - what R1 refuses - and merging it would hide that. Said,
        and nothing is closed on it."""
        if clashed:
            examples = ", ".join(sorted(clashed)[:2])
            self.note(f"{len(clashed)} id(s) came twice in the listing with a "
                      f"different title, place or address ({examples}); the first was "
                      f"kept and nothing is closed from this poll", incomplete=True)

    # ------------------------------------------------------------------ one entry
    def _read_entry(self, client: httpx.Client, base: str, domain: str, entry: dict,
                    key: str, url: str | None) -> tuple[RawPosting, int | None]:
        """One listing entry read whole, and the status its detail came back with:
        an int, or None when no response was ever in hand (as `workday._read_entry`).

        Title, place, date and address come from the listing entry alone, so that a
        posting reads the same whether or not its detail loaded; the detail adds the
        advert text and nothing else."""
        title = (entry.get("name") or "").strip() if isinstance(
            entry.get("name"), str) else ""
        location = _location(entry.get("locations"))
        parts = [title, location]
        body, status = self._detail(client, base, domain, key)
        if body:
            parts.append(body)
        time.sleep(POLITE_DELAY)
        return RawPosting(
            platform_key=key,
            title=title,
            location=location,
            url=url,
            published_at=_published(entry.get("postedTs")),
            text=" \n".join(p for p in parts if p),
            raw=entry,
        ), status

    # --------------------------------------------------------------------- detail
    def _detail(self, client: httpx.Client, base: str, domain: str,
                key: str) -> tuple[str | None, int | None]:
        """(advert text, status). A failure is survivable and quiet, as on Workday:
        the posting is still recorded, with its listing text, and only a refusal
        leaves a note (`retrying`). A 404, a 5xx once the attempts are spent, a body
        that is not JSON, an envelope that is not a success and a position with no
        `jobDescription` all give no text and the status that came back."""
        try:
            response = self.retrying(
                lambda: client.get(f"{base}/api/pcsx/position_details",
                                   params={"position_id": key, "domain": domain}),
                what=f"the advert {key}")
        except (AdapterError, httpx.HTTPError):
            return None, None
        status = response.status_code
        if status != 200:
            return None, status
        try:
            data = _envelope(response)
        except AdapterError:
            return None, status
        html = data.get("jobDescription")
        if not isinstance(html, str):
            return None, status
        return _plain(html) or None, status


def _where(source: dict) -> tuple[str, str]:
    """The board's address and the employer's domain, each checked before use.

    The address comes from `identifier` alone, the tenant. `endpoint`, the generic
    column every source has, is not read: it is documentation for the human (the
    board's `/careers` page), so a stale or differently written one can neither
    redirect the requests nor refuse a source that is otherwise right."""
    identifier = source.get("identifier")
    if not isinstance(identifier, str) or not _LABEL.match(identifier):
        raise AdapterError(
            f"an eightfold source's identifier must be the tenant alone, the "
            f"<tenant> of <tenant>.eightfold.ai (got {_short(identifier)})")
    host = f"{identifier.lower()}.eightfold.ai"
    base = f"https://{host}"
    domain = source.get("domain")
    if domain is None or domain == "":
        raise AdapterError(
            "an eightfold source needs its 'domain' parameter: the employer's own "
            "domain as the board knows it, without which the board refuses every "
            "request")
    if not isinstance(domain, str) or not _DOMAIN.match(domain):
        raise AdapterError(
            f"the 'domain' parameter must be a bare domain such as example.invalid, "
            f"with no scheme, path or port (got {_short(domain)})")
    return base, domain


def _envelope(response: httpx.Response) -> dict:
    """The `data` of a successful envelope, or AdapterError.

    The HTTP status is 200 by the time this is called; the envelope carries a status
    of its own and an error message, and either one saying otherwise is a failure,
    not an empty board."""
    try:
        payload = response.json()
    except ValueError as exc:
        raise AdapterError("response was not JSON") from exc
    if not isinstance(payload, dict):
        raise AdapterError("response was not a JSON object")
    error = payload.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    status = payload.get("status")
    if status != 200 or isinstance(status, bool) or message:
        said = f": {_clean(message)}" if message else ""
        raise AdapterError(f"the board answered HTTP 200 with status "
                           f"{_short(status)} in its envelope{said}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise AdapterError("response had no 'data' object")
    return data


def _key(entry: dict) -> str | None:
    """`str(id)`, or None. `displayJobId` is never a fallback: it is another
    numbering - the employer's own requisition - and a posting keyed by it on the
    poll its id was missing would come back under its id on the next one, as a new
    posting, while the first was closed."""
    value = entry.get("id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip() and value == value.strip():
        return value
    return None


def _bounded(keyless: int, counts: list[int], seen: dict) -> int:
    """The keyless count, never more than the fullest view holds beside the keyed
    entries read - where `_absorb` cannot tell a position read twice it counts it
    again, and a walk that runs long can count far past the board - and never 0 once
    one was counted."""
    if not keyless:
        return 0
    return max(1, min(keyless, max(counts) - len(seen)))


def _switched(counts: list[int]) -> bool:
    """Whether the answers end in a switch of snapshot: at least `SWITCH_RUN` in a row
    carry one `count`, and no answer before them carried it. A count seen before is
    copies answering in turn, which the walk already survives; a shorter run is a
    stale page or two, which it survives too."""
    last = counts[-1]
    run = 0
    for declared in reversed(counts):
        if declared != last:
            break
        run += 1
    return SWITCH_RUN <= run < len(counts) and last not in counts[:-run]


def _runs(counts: list[int]) -> str:
    """One walk's counts for the trace: `2065 x212, 2056 x48`, a run per change of
    count, at most `TRACE_RUNS` of them and then how many more."""
    runs: list[list[int]] = []
    for declared in counts:
        if runs and runs[-1][0] == declared:
            runs[-1][1] += 1
        else:
            runs.append([declared, 1])
    said = ", ".join(f"{declared} x{n}" for declared, n in runs[:TRACE_RUNS])
    more = len(runs) - TRACE_RUNS
    if more > 0:
        said += f", ... {more} more run{'' if more == 1 else 's'}"
    return said or "none"


def _linked(page: list, start: int, seen: dict) -> bool:
    """Whether a page joins what was read: at start 0, always; otherwise when its first
    keyed entry has already been read. A page with no keyed entry cannot show it."""
    if start == 0:
        return True
    for entry in page:
        key = _key(entry)
        if key is not None:
            return key in seen
    return False


def _face(entry: dict) -> tuple:
    """What R1 compares, as the listing gives it: title, places, address."""
    return (entry.get("name"), entry.get("locations"), entry.get("positionUrl"))


def _location(value) -> str | None:
    """`locations`, a list of strings, joined with "; " as the Workday and sitemap
    adapters join several places. `standardizedLocations` is not read: the one
    measured said "Multiple Locations", a count where a place should be."""
    if not isinstance(value, list):
        return None
    places = [v.strip() for v in value if isinstance(v, str) and v.strip()]
    return "; ".join(dict.fromkeys(places)) or None


def _url(base: str, path) -> str | None:
    """`positionUrl` under the board's own address. Only a path is taken: anything
    else - absent, absolute, protocol-relative - gives no address rather than one
    pointing somewhere this adapter did not read."""
    if isinstance(path, str) and path.startswith("/") and not path.startswith("//"):
        return f"{base}{path}"
    return None


def _published(value) -> str | None:
    """`postedTs`, unix seconds, as the UTC date - the form the Workday adapter
    emits. A value that is not an integer, or falls before 2000 or more than a day
    in the future (a timestamp in milliseconds does), is not a date: None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    try:
        when = datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if when < _EARLIEST or when > datetime.now(timezone.utc) + timedelta(days=1):
        return None
    return when.date().isoformat()


def _clean(message) -> str:
    text = _CONTROL.sub(" ", str(message))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= MESSAGE_CAP else text[:MESSAGE_CAP] + "..."


def _short(value) -> str:
    return repr(_clean(value)) if isinstance(value, str) else _clean(repr(value))
