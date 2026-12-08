"""Workday adapter.

Where most of the large enterprises in the watched population live. Unlike the other
platforms here it is a **POST** API, which is why a straightforward GET probe found
nothing for Salesforce, Zalando, Guidewire or Zendesk during the census — they were
reachable all along.

The endpoint is `/wday/cxs/{tenant}/{site}/jobs`, takes `{limit, offset, searchText}`
and answers `{total, jobPostings:[...]}`. Twenty per page is the server's cap. Each
posting's `externalPath` leads to a detail document carrying the advert text, which
the rule engine needs for the gates that live in prose.

The source's `endpoint` is the list URL, recorded by a human during discovery. It is
not derived from the employer name: a Workday tenant and its site name are two
separate strings that no amount of guessing produces — "zendesk/zendesk" happens to
repeat, "guidewire/external" does not.
"""
from __future__ import annotations

import re
import time

import httpx

from .base import Adapter, AdapterError, RawPosting

# "2 Locations", "3 Locations": a count where a place should be.
_IS_COUNT = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)

PAGE = 20             # the server's cap, regardless of what you ask for
MAX_PAGES = 40        # 800 postings
POLITE_DELAY = 0.25

# The status `_read_entry` reports when no detail request was made AT ALL, because the
# listing entry carried no `externalPath` and so has no advert to ask for.
#
# It exists because `None` is spoken for and must stay so: `None` means a request was
# sent and the transport failed on every attempt (`base.py:281-282`), which a caller
# re-reading adverts files as "we never heard back". Saying that about an entry nobody
# asked about would report a row as unreachable that was never reached for.
#
# It is NEGATIVE rather than the conventional 0 of "no response", for one reason: 0 is
# falsy, so `if status:` and `if not status:` collapse it with `None` - the one value it
# exists to be told apart from. -1 cannot be confused with an answer and cannot be
# confused with silence.
#
# WHAT A CALLER MUST DO WITH IT, because no choice of value defends against this.
# An earlier version of this comment said only `fetch` can see it. That is FALSE, and
# false for exactly the population the re-read command targets: a posting created from
# a path-less entry carries a listing-only text, which is what `reread-text` selects,
# and its `raw` is that entry - with no `externalPath`. So a command rebuilding the
# entry from `posting.raw` gets NOT_ASKED on the first such row.
#
# It must therefore be tested for BEFORE any comparison against a real status. A chain
# that reaches `elif status != 200` first files it as a non-200, i.e. as something
# worth asking again; it is the opposite of that. It means "this posting has no advert
# to read, and never will have" - not "the platform refused us", and not "we never
# heard back".
NOT_ASKED = -1


class WorkdayAdapter(Adapter):
    platform = "workday"

    def fetch(self, source: dict, known_keys: set[str] | None = None,
              detail_budget: int | None = None,
              progress=None) -> list[RawPosting]:
        self.identify(source)
        endpoint = source.get("endpoint")
        if not endpoint:
            raise AdapterError(
                "a workday source needs its endpoint recorded: the tenant and the "
                "site name are two separate strings and neither follows from the "
                "employer's name")
        known = known_keys or set()
        base = endpoint.rsplit("/jobs", 1)[0]
        public = _public_base(endpoint)

        with self.client() as client:
            if progress is not None:
                progress(0, None, "listing postings")
            postings = self._list(client, endpoint)
            out: list[RawPosting] = []
            spent = 0
            to_read = sum(1 for e in postings
                          if (e.get("externalPath") or "") not in known)
            keyless = 0
            for entry in postings:
                path = entry.get("externalPath") or ""
                key = _key(entry, path)
                if key is None:
                    # Never emitted under a made-up key - not under "None", which is
                    # what `str()` made of a missing title, one key shared by every
                    # such entry so that they merged into one - and no longer left
                    # out in silence either. Counted, and said below, as the
                    # Greenhouse, SmartRecruiters and Ashby adapters do.
                    keyless += 1
                    continue
                url = f"{public}{path}" if path else None

                if key in known:
                    out.append(RawPosting(platform_key=key, title="", url=url,
                                          resighting=True))
                    continue

                # Past the budget a new posting is left out and declared, never
                # recorded from the listing alone: a listing-only text is judged on a
                # title, and the posting is not new again when its advert is read.
                # A spent budget is waited for because it is spent in order: every
                # entry read becomes a known key, so the backlog ahead of this one
                # shrinks each poll and a later poll reaches it. A detail that FAILS
                # is not waited for, because nothing says a later poll would load it,
                # and holding the posting back for it could hide an opening for good.
                # Path-less entries have no detail to wait for and are emitted as
                # before.
                if path and detail_budget is not None and spent >= detail_budget:
                    self.deferred(url or key, detail_budget)
                    continue

                if path:
                    spent += 1
                posting, _status = self._read_entry(client, base, entry, key, url)
                out.append(posting)
                if progress is not None and spent:
                    progress(spent, to_read, "adverts read")
        if keyless:
            if keyless == len(postings):
                # Judged over the whole listing, every page of it: not one entry on a
                # non-empty board carries anything to key it by. That is a response no
                # longer shaped as this adapter was written for, never an empty board.
                raise AdapterError(
                    f"all {keyless} postings came without an 'externalPath', "
                    f"'bulletFields' or a title, the only things this adapter takes "
                    f"a key from - the response has changed shape")
            # `incomplete`, because the listing returned is demonstrably shorter than
            # the board: a posting recorded on an earlier run that comes keyless today
            # would otherwise be closed by close_missing while still open.
            self.note(f"{keyless} {'posting came' if keyless == 1 else 'postings came'}"
                      f" without an 'externalPath', 'bulletFields' or a title and not "
                      f"recorded: without one of them there is no key to record a "
                      f"posting under", incomplete=True)
        return out

    # -------------------------------------------------------------------- listing
    def _list(self, client: httpx.Client, endpoint: str) -> list[dict]:
        collected: list[dict] = []
        offset = 0
        total: int | None = None
        for _ in range(MAX_PAGES):
            # Through the retrying helper: a 503 from the tenant's load balancer on
            # page nine used to throw away the eight pages already read and report
            # the employer as failing for the day. The helper raises the same
            # AdapterError once the attempts are spent, so what a real outage looks
            # like from here has not changed.
            response = self.retrying(
                lambda: client.post(
                    endpoint,
                    json={"limit": PAGE, "offset": offset, "searchText": "",
                          "appliedFacets": {}},
                    headers={"Content-Type": "application/json"},
                ),
                what=f"the listing at offset {offset}",
            )
            if response.status_code == 404:
                raise AdapterError(
                    "endpoint not found (404) - the tenant or site name is wrong, "
                    "not the employer quiet", http_status=404)
            if response.status_code != 200:
                raise AdapterError(f"HTTP {response.status_code}",
                                   http_status=response.status_code)
            try:
                payload = response.json()
            except ValueError as exc:
                raise AdapterError("response was not JSON") from exc

            page = payload.get("jobPostings")
            if page is None:
                raise AdapterError("response had no 'jobPostings' key")
            collected.extend(page)
            # Workday reports `total` on the FIRST page only; every later page says
            # 0. Trusting it per page makes the loop stop after two pages and return
            # a third of the board, silently - 40 postings out of 127 when this was
            # found. The first page's figure is kept and used instead.
            if total is None:
                total = payload.get("total") or None
            offset += PAGE
            if len(page) < PAGE or (total is not None and offset >= total):
                break
            time.sleep(POLITE_DELAY)
        else:
            # The loop ran out of its own pages, not out of board: MAX_PAGES is this
            # adapter's ceiling and nothing to do with the platform. Reaching it was
            # being reported as "pagination is incomplete", the message written for a
            # board that stops answering halfway - so a board larger than 800
            # postings was recorded as a failing source every single day, and the
            # digest said so, which is how a reader learns to stop reading failures.
            #
            # It is not `ok` either. The listing really is short, so `incomplete`
            # stays set and close_missing will not retire a posting on the strength
            # of this poll. What changes is that a configured limit is described as a
            # configured limit, and the postings are kept instead of thrown away.
            if total is not None and len(collected) < total:
                self.note(
                    f"stopped at this adapter's own page cap of {MAX_PAGES} pages "
                    f"({len(collected)} of the {total} postings the board declares) "
                    f"- not a fault and not the whole board either, so the "
                    f"{len(collected)} returned are used and nothing is closed from "
                    f"this poll; raise MAX_PAGES to read the rest",
                    incomplete=True)
                return collected
        if total is not None and len(collected) < total:
            short = total - len(collected)
            if short <= _tolerable(total):
                # A large board paginated twenty at a time takes a minute to walk,
                # and a posting taken down in that minute leaves the count one
                # short. That is a board behaving normally, so the postings are
                # kept and the shortfall is reported as a note rather than thrown
                # away as a failure - but the caller records the poll as `partial`,
                # which keeps it out of the set of healthy sources, so nothing gets
                # closed on the strength of an incomplete listing.
                self.note(
                    f"listing was {short} short of its declared {total} postings "
                    f"- consistent with the board changing while it was being "
                    f"read, so the {len(collected)} returned are used and nothing "
                    f"is closed from this poll",
                    incomplete=True)
                return collected
            # Said out loud rather than returned quietly: a partial board looks
            # exactly like an employer that has fewer openings than it does. This
            # was 40 of 127 when it was found.
            raise AdapterError(
                f"listing stopped at {len(collected)} of {total} postings - "
                f"pagination is incomplete, which is not the same as a small board")
        return collected

    # ------------------------------------------------------------------ one entry
    def _read_entry(self, client: httpx.Client, base: str, entry: dict, key: str,
                    url: str | None) -> tuple[RawPosting, int | None]:
        """One listing entry read whole, and the status its advert came back with.

        Lifted out of `fetch` so that `fetch` and the command that re-reads a posting
        whose stored text is only its listing row share ONE formula - the reason
        `backfill.py:11-14` gives for the same choice there. A second formula for the
        same text is a second answer to "what does this posting say", and the two
        drift silently: the posting keeps whichever text was written last.

        The second element is the final HTTP status of the detail request:

        * an `int`, which includes a 200 whose body would not parse - that is a 200
          that held no advert, not a silence;
        * `None`, and only this, when the transport failed on the last attempt and
          `retrying` raised `AdapterError` (`base.py:281-282`), so that no response
          was ever in hand;
        * `NOT_ASKED`, when the entry has no `externalPath` and there was no advert to
          ask for - no request is made at all. This is the case `None` must not be
          stretched to cover, and a re-reading caller DOES reach it: see the constant
          for why, and for the rule that it must be tested for before any comparison
          against a real status.

        Nothing here decides what a status means. A caller that re-reads adverts has
        to tell "they refused us" from "we never reached them" from "they answered and
        had no advert", and those are three statuses, not three labels invented here.

        `key` and `url` are passed in rather than re-derived. `fetch` has worked them
        out already to decide whether this entry is known or past the budget, and a
        second derivation of the platform key is the one duplication that could
        attribute a re-read advert to a different posting than the one asked about.
        """
        path = entry.get("externalPath") or ""
        title = (entry.get("title") or "").strip()
        location = entry.get("locationsText")
        parts = [title, location]
        status: int | None = NOT_ASKED

        if path:
            body, detailed, status = self._detail(client, base, path)
            if body:
                parts.append(body)
            # The listing's "2 Locations" carries no place at all, so the
            # detail document's version replaces it when there is one.
            if detailed and (not location or _IS_COUNT.match(location)):
                location = detailed
                parts[1] = location
            time.sleep(POLITE_DELAY)

        return RawPosting(
            platform_key=key,
            title=title,
            location=location,
            url=url,
            published_at=_posted_on(entry.get("postedOn")),
            text=" \n".join(p for p in parts if p),
            raw=entry,
        ), status

    # --------------------------------------------------------------------- detail
    def _detail(self, client: httpx.Client, base: str,
                path: str) -> tuple[str | None, str | None, int | None]:
        """Return (advert text, real location, the status it came back with).

        A failure is survivable and deliberately quiet: the posting is still recorded
        and still shown, just with fewer labels. Discarding it because its
        description would not load would turn a minor fault into a missing opening.

        The location matters as much as the text here. Workday's listing hides
        multi-site postings behind "2 Locations" — 42 of 127 on the first board
        tested, a third of it — and a posting with no parseable place cannot be
        filtered by the facet that matters most.

        The status is returned rather than collapsed, and the three failures that used
        to share one `except` clause no longer do. A body that will not parse is a
        RESPONSE: the platform answered, with something that holds no advert, and
        reporting it as the `None` of a transport failure would have a caller say "we
        never reached them" about a row where we did. A body that parses to something
        other than an object is read the same way, and guarded rather than left to
        raise: in bulk one such advert would abort a whole command.
        """
        try:
            # Retried like the listing, but AdapterError is caught here rather than
            # allowed out: a detail document that will not load costs this posting a
            # few labels, and letting the retry helper's final AdapterError escape
            # would turn that into the whole employer failing for the day.
            response = self.retrying(lambda: client.get(f"{base}{path}"),
                                     what=f"the advert at {path}")
        except (AdapterError, httpx.HTTPError):
            # No response in hand either way, so no status.
            return None, None, None
        status = response.status_code
        if status != 200:
            return None, None, status
        try:
            payload = response.json()
        except ValueError:
            # They answered. The answer just held no readable advert.
            return None, None, status
        if not isinstance(payload, dict):
            # A JSON array, or a bare string or number, parses perfectly well and has
            # no `.get`. This line sits outside the `try` and used to raise
            # `AttributeError: 'list' object has no attribute 'get'` straight out of
            # the adapter, which `run.py:156` records as the WHOLE employer failing
            # for the day - the outcome the AdapterError catch above exists to
            # prevent, reached through another door. Read the same way as a body that
            # will not parse: they answered, and the answer held no advert.
            return None, None, status
        info = payload.get("jobPostingInfo") or {}

        text = _plain(info.get("jobDescription") or "") or None

        places: list[str] = []
        primary = info.get("location")
        if isinstance(primary, str) and primary.strip():
            places.append(primary.strip())
        for extra in info.get("additionalLocations") or []:
            if isinstance(extra, str) and extra.strip():
                places.append(extra.strip())
        if info.get("remoteType"):
            places.append("Remote")
        return text, "; ".join(dict.fromkeys(places)) or None, status


def _key(entry: dict, path: str) -> str | None:
    """The key of one listing entry, or None when it has nothing to be keyed by.

    Every key this returns is byte-for-byte the one recorded before the keyless rule:
    the path; else `str()` of the bullet fields - no such key is on record: measured
    read-only on a copy of production on 2026-12-08, all 1,549 distinct Workday keys
    on four sources were paths, so this is the rendering kept for any that comes;
    else the title, unstripped. Only what used to be a key of no use returns None:
    a title that is missing or None (it was keyed "None"), empty (it was skipped in
    silence) or only whitespace (a key of spaces, which the runner's guard refuses
    as empty, failing the whole poll).
    """
    if path:
        return path
    bullets = entry.get("bulletFields")
    if bullets:
        return str(bullets)
    title = entry.get("title")
    if title is None or not str(title).strip():
        return None
    return str(title)


def _tolerable(total: int) -> int:
    """How much shorter than its own count a board may be before it is a fault.

    Two postings, or one percent, whichever is larger. The shape matters more than
    the numbers: a handful of removals during a walk through hundreds of postings is
    the board being busy, while a shortfall that scales with the board is pagination
    breaking. The real fault this guard was built for was 40 of 127 - a third of the
    board missing - and it still fails that, by a wide margin.

    Deliberately not a percentage alone: on a 30-posting board one percent rounds to
    nothing, and one removal would be a failure again.
    """
    return max(2, total // 100)


def _public_base(endpoint: str) -> str:
    """Turn the API endpoint into the page a human opens.

    `https://x.wd1.myworkdayjobs.com/wday/cxs/x/Site/jobs` becomes
    `https://x.wd1.myworkdayjobs.com/Site`, which is where `externalPath` hangs off.
    """
    match = re.match(r"(https://[^/]+)/wday/cxs/[^/]+/([^/]+)/jobs", endpoint)
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    return endpoint.rsplit("/wday/", 1)[0]


def _posted_on(value) -> str | None:
    """Workday reports recency as prose: "Posted 3 Days Ago", "Posted Today".

    Converted to a day offset the rest of the system can order by. Only the shapes
    actually observed are handled; anything else is left alone rather than guessed,
    because a wrong date silently changes what counts as new.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    lowered = text.lower()
    from datetime import date, timedelta

    if "today" in lowered:
        return date.today().isoformat()
    if "yesterday" in lowered:
        return (date.today() - timedelta(days=1)).isoformat()
    match = re.search(r"(\d+)\+?\s*(day|week|month)", lowered)
    if match:
        count = int(match.group(1))
        unit = match.group(2)
        days = count * {"day": 1, "week": 7, "month": 30}[unit]
        return (date.today() - timedelta(days=days)).isoformat()
    return None


_ENTITIES = {"&lt;": "<", "&gt;": ">", "&amp;": "&", "&quot;": '"', "&#39;": "'",
             "&nbsp;": " "}


def _plain(html: str) -> str:
    text = html if isinstance(html, str) else str(html)
    for entity, char in _ENTITIES.items():
        text = text.replace(entity, char)
    text = re.sub(r"<[^>]{0,300}>", " ", text)
    return re.sub(r"\s+", " ", text).strip()
