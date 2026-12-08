"""SmartRecruiters adapter.

Second-largest platform in the watched population after Greenhouse, and the one that
reaches the best structural fit on the whole candidate list.

The listing is paginated and carries title, location and release date, but **not the
job advert text** — which the rule engine needs, because that is where language
requirements, sponsorship statements and seniority thresholds live. So the text comes
from a second request per posting, made only for postings not already recorded.

The listing also carries `experienceLevel` as a structured field, which is one of the
gates otherwise inferred from prose.
"""
from __future__ import annotations

import re
import time

import httpx

from .base import Adapter, AdapterError, RawPosting

LIST = "https://api.smartrecruiters.com/v1/companies/{identifier}/postings"
DETAIL = "https://api.smartrecruiters.com/v1/companies/{identifier}/postings/{posting}"

PAGE = 100            # the endpoint's maximum
MAX_PAGES = 15        # 1,500 postings is more than any watched board
POLITE_DELAY = 0.2


class SmartRecruitersAdapter(Adapter):
    platform = "smartrecruiters"

    def fetch(self, source: dict, known_keys: set[str] | None = None,
              detail_budget: int | None = None,
              progress=None) -> list[RawPosting]:
        self.identify(source)
        identifier = source["identifier"]
        known = known_keys or set()

        with self.client() as client:
            if progress is not None:
                progress(0, None, "listing postings")
            listings = self._list(client, identifier)
            out: list[RawPosting] = []
            spent = 0
            # Counted over the ones needing a second request; the known ones are free
            # and including them would make a slow run look fast.
            to_read = sum(1 for e in listings
                          if str(e.get("id") or e.get("uuid") or "") not in known)
            keyless = 0
            for entry in listings:
                key = str(entry.get("id") or entry.get("uuid") or "")
                if not key:
                    # Never emitted under a made-up key, and no longer left out in
                    # silence either: counted, and said below, as the Ashby adapter
                    # does. Judged over the whole listing, every page of it.
                    keyless += 1
                    continue
                if key in known:
                    out.append(RawPosting(platform_key=key, title="",
                                          url=self._public_url(entry, identifier),
                                          resighting=True))
                    continue

                # Past the budget a new posting is left out and declared, never
                # recorded from the listing alone - see the Workday adapter for why a
                # spent budget is waited for and a failed detail is not.
                if detail_budget is not None and spent >= detail_budget:
                    self.deferred(self._public_url(entry, identifier) or key,
                                  detail_budget)
                    continue

                spent += 1
                posting, _status = self._read_entry(client, identifier, entry, key)
                out.append(posting)
                if progress is not None and spent:
                    progress(spent, to_read, "adverts read")
            if keyless:
                if keyless == len(listings):
                    # Not one posting on a non-empty listing has an id or a uuid: not
                    # a quirk of one posting but a response no longer shaped as this
                    # adapter was written for. Reported as the failure it is, never as
                    # an empty board.
                    raise AdapterError(
                        f"all {keyless} postings came without an 'id' or a 'uuid', "
                        "the only stable keys this adapter accepts - the response "
                        "has changed shape")
                # `incomplete`, because the listing returned is demonstrably shorter
                # than the board: a posting recorded on an earlier run whose key is
                # missing today would otherwise be closed by close_missing while
                # still open.
                self.note(_count(keyless, "posting came", "postings came")
                          + " without an 'id' or a 'uuid' and not recorded: without "
                          "one there is no stable key to record a posting under",
                          incomplete=True)
        return out

    # -------------------------------------------------------------------- listing
    def _list(self, client: httpx.Client, identifier: str) -> list[dict]:
        url = LIST.format(identifier=identifier)
        collected: list[dict] = []
        offset = 0
        for _ in range(MAX_PAGES):
            try:
                response = client.get(url, params={"limit": PAGE, "offset": offset})
            except httpx.HTTPError as exc:
                raise AdapterError(f"transport: {type(exc).__name__}") from exc
            if response.status_code == 404:
                raise AdapterError(
                    f"company '{identifier}' not found (404) - the identifier is "
                    "wrong, not the employer quiet", http_status=404)
            if response.status_code != 200:
                raise AdapterError(f"HTTP {response.status_code}",
                                   http_status=response.status_code)
            try:
                payload = response.json()
            except ValueError as exc:
                raise AdapterError("response was not JSON") from exc

            page = payload.get("content")
            if page is None:
                raise AdapterError("response had no 'content' key")
            collected.extend(page)
            total = payload.get("totalFound")
            offset += PAGE
            if len(page) < PAGE or (total is not None and offset >= total):
                break
            time.sleep(POLITE_DELAY)
        return collected

    # ------------------------------------------------------------------ one entry
    def _read_entry(self, client: httpx.Client, identifier: str, entry: dict,
                    key: str) -> tuple[RawPosting, int | None]:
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
          was ever in hand.

        Nothing here decides what a status means. A caller that re-reads adverts has
        to tell "they refused us" from "we never reached them" from "they answered and
        had no advert", and those are three statuses, not three labels invented here.
        """
        title = (entry.get("name") or "").strip()
        location = _location(entry.get("location"))
        text_parts = [title, location, _labels(entry)]

        body, status = self._detail(client, identifier, key)
        if body:
            text_parts.append(body)
        time.sleep(POLITE_DELAY)

        return RawPosting(
            platform_key=key,
            title=title,
            location=location,
            url=self._public_url(entry, identifier),
            published_at=entry.get("releasedDate") or entry.get("createdOn"),
            text=" \n".join(p for p in text_parts if p),
            raw=entry,
        ), status

    # --------------------------------------------------------------------- detail
    def _detail(self, client: httpx.Client, identifier: str,
                posting: str) -> tuple[str | None, int | None]:
        """The advert text, and the status the platform answered with.

        A failure here is survivable and silent on purpose. Without the text the
        posting is still recorded and still shown; it just carries fewer labels.
        Dropping the posting because its description would not load would turn a minor
        fault into a missing opening.

        Through `retrying` now, where this used to call `client.get` directly, and
        that changes a DAILY path and not only the re-read command's: an ordinary poll
        of this platform now retries a detail that drops the connection or answers
        5xx, and stops after ONE request on a 429 with no `Retry-After` - which is a
        refusal rather than a throttle - leaving the note that says so
        (`base.py:291-308`).

        `AdapterError` is caught for the reason Workday catches it
        (`workday.py:325`): `retrying` raises once the attempts are spent, and letting
        that out of here would fail the WHOLE poll for the employer instead of costing
        this one posting its labels.

        The two failures sit in SEPARATE clauses on purpose. A body that will not
        parse is a response: the platform answered, with something that holds no
        advert. Collapsing it into the `None` of a transport failure would have the
        re-read command report "we never reached them" about a row where we did. A
        body that parses to something other than an object is read the same way, and
        guarded rather than left to raise: in bulk one such advert would abort a whole
        command.
        """
        try:
            response = self.retrying(
                lambda: client.get(DETAIL.format(identifier=identifier,
                                                 posting=posting)),
                what=f"the advert for {posting}")
        except (AdapterError, httpx.HTTPError):
            # No response in hand either way, so no status: `retrying` turns the
            # transport failure of a last attempt into AdapterError, and a bare httpx
            # error could only arrive here from a caller that bypassed it.
            return None, None
        status = response.status_code
        if status != 200:
            return None, status
        try:
            payload = response.json()
        except ValueError:
            # They answered. The answer just held no readable advert.
            return None, status
        if not isinstance(payload, dict):
            # A JSON array, or a bare string or number, parses perfectly well and has
            # no `.get`. The line below sits outside the `try` and used to raise
            # `AttributeError: 'list' object has no attribute 'get'` straight out of
            # the adapter, which `run.py:156` records as the WHOLE employer failing
            # for the day - the outcome the AdapterError catch above exists to
            # prevent, reached through another door. Read the same way as a body that
            # will not parse: they answered, and the answer held no advert.
            return None, status

        sections = (payload.get("jobAd") or {}).get("sections") or {}
        chunks: list[str] = []
        for key in ("companyDescription", "jobDescription", "qualifications",
                    "additionalInformation"):
            section = sections.get(key) or {}
            text = section.get("text")
            if text:
                chunks.append(_plain(text))
        return " \n".join(chunks) or None, status

    @staticmethod
    def _public_url(entry: dict, identifier: str) -> str | None:
        ref = entry.get("ref")
        if isinstance(ref, str) and ref.startswith("http"):
            # The API's own `ref` is the API URL, not the page a human opens.
            pass
        slug = entry.get("id")
        if not slug:
            return None
        return f"https://jobs.smartrecruiters.com/{identifier}/{slug}"


def _location(raw) -> str | None:
    """Flatten into the same free text the other adapters produce.

    One location parser serves every adapter, so each one flattens into the shape
    `places.py` already understands rather than inventing a second format.
    """
    if not isinstance(raw, dict):
        return None
    bits = [raw.get("city"), raw.get("region"), raw.get("country")]
    flat = [str(b) for b in bits if b]
    if raw.get("remote"):
        flat.append("Remote")
    return ", ".join(dict.fromkeys(flat)) or None


def _labels(entry: dict) -> str:
    """Structured fields worth putting in front of the rule engine.

    `experienceLevel` in particular is a gate this platform states outright instead
    of leaving to be inferred from prose.
    """
    parts = []
    for key in ("experienceLevel", "typeOfEmployment", "department", "function",
                "industry"):
        value = entry.get(key)
        if isinstance(value, dict):
            label = value.get("label") or value.get("id")
            if label:
                parts.append(str(label))
    return " \n".join(parts)


_ENTITIES = {"&lt;": "<", "&gt;": ">", "&amp;": "&", "&quot;": '"', "&#39;": "'",
             "&nbsp;": " "}


def _plain(html: str) -> str:
    text = html
    for entity, char in _ENTITIES.items():
        text = text.replace(entity, char)
    text = re.sub(r"<[^>]{0,300}>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"
