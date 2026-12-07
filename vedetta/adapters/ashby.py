"""Ashby job board adapter.

The public posting API needs no authentication and, like Greenhouse, answers in one
request with every listed posting and its full advert text:

    GET https://api.ashbyhq.com/posting-api/job-board/{board}
    -> {"jobs": [...], "apiVersion": "1"}

What follows was measured on a real response, and where Ashby's documentation says
otherwise the response wins:

* every posting carries an ``id``, a UUID, as its first key. The documentation does
  not list it. It is the only identifier that is not derived from the title, so it is
  the platform key, and a posting without one is not emitted at all (see ``fetch``);
* ``jobUrl`` is ``https://jobs.ashbyhq.com/{board}/{id}`` - the same UUID, not a slug;
* ``descriptionPlain`` is in the listing itself, so there is no second request, no
  detail budget and nothing to re-sight: ``known_keys`` and ``detail_budget`` do not
  apply, exactly as for Greenhouse;
* any field can be absent, and the documentation does not say whether absent means
  omitted or ``null``. Both are read the same way here.

The documentation is silent on rate limits, on pagination and on what a board that
does not exist answers. None of the three is guessed at below.
"""
from __future__ import annotations

import re

from .base import Adapter, AdapterError, RawPosting

BASE = "https://api.ashbyhq.com/posting-api/job-board/{identifier}"
PUBLIC = "https://jobs.ashbyhq.com/{identifier}/{key}"


class AshbyAdapter(Adapter):
    platform = "ashby"

    def fetch(self, source: dict, known_keys: set[str] | None = None,
              detail_budget: int | None = None,
              progress=None) -> list[RawPosting]:
        self.identify(source)
        # The identifier is the board name and is used EXACTLY as written: board names
        # can contain a dot, and a dot here is part of the name, not a domain to strip.
        identifier = source["identifier"]
        url = source.get("endpoint") or BASE.format(identifier=identifier)

        # One board measured at 3 MB in a single response, the advert texts included.
        # Nothing in the adapters caps a response's size - `base.py` sets only the
        # 25-second timeout - so it passes; if a board ever outgrows the timeout, this
        # is where it will show, as a transport error on the poll.
        #
        # `includeCompensation` is deliberately not asked for: no rule reads it, and it
        # would grow an already large answer.
        #
        # Through `retrying`, unlike the older Greenhouse adapter: one 503 or one
        # dropped connection would otherwise fail the employer for the day.
        with self.client() as client:
            response = self.retrying(lambda: client.get(url), what="the job board")
            if response.status_code == 404:
                raise AdapterError(
                    f"board '{identifier}' not found (404) - the identifier is wrong, "
                    "not the employer quiet",
                    http_status=404,
                )
            if response.status_code != 200:
                raise AdapterError(f"HTTP {response.status_code}",
                                   http_status=response.status_code)
            try:
                payload = response.json()
            except ValueError as exc:
                raise AdapterError("response was not JSON",
                                   http_status=response.status_code) from exc

        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            raise AdapterError("response had no 'jobs' list")

        out: list[RawPosting] = []
        keyless = 0
        unlisted = 0
        for job in jobs:
            key = job.get("id") if isinstance(job, dict) else None
            if not isinstance(key, str) or not key.strip():
                # NEVER emitted under a key made up from anything else. A key that is
                # not the platform's own id changes whenever its source does, and every
                # change makes the same posting new again - a duplicate in the database
                # and old news in the digest, every run. Counted instead, below.
                keyless += 1
                continue
            if job.get("isListed") is False:
                # Ashby's own words: an unlisted posting "should only be available via
                # direct link". Left out because the board leaves it out - but counted
                # and said, never dropped quietly. Only an explicit `false` counts: a
                # posting whose flag is missing is emitted, because guessing it away
                # would be the silent drop this project exists to prevent.
                unlisted += 1
                continue

            title = (job.get("title") or "").strip()
            location = _location(job)
            out.append(
                RawPosting(
                    platform_key=key,
                    title=title,
                    location=location,
                    url=job.get("jobUrl") or PUBLIC.format(identifier=identifier,
                                                           key=key),
                    # "When the posting was LAST published", in Ashby's words - not the
                    # first time. It can move forward on a re-publish, so it is not a
                    # date of first appearance and nothing should read it as one.
                    published_at=job.get("publishedAt"),
                    # The plain text, never `descriptionHtml`: the rule engine matches
                    # words, and markup would only be noise between them.
                    text=" \n".join(filter(None, [title, location,
                                                  job.get("descriptionPlain")])),
                    raw=job,
                )
            )

        if keyless:
            if keyless == len(jobs):
                # Not one posting on a non-empty board has an id: that is not a quirk
                # of one posting but a response no longer shaped as this adapter was
                # written for - `id` is undocumented. Reported as the failure it is,
                # never as an empty board.
                raise AdapterError(
                    f"all {keyless} postings came without an 'id', the only stable "
                    "key this adapter accepts - the response has changed shape")
            # `incomplete`, because the listing returned is demonstrably shorter than
            # the board: a posting recorded on an earlier run whose id is missing
            # today would otherwise be closed by close_missing while still open.
            self.note(_count(keyless, "posting came", "postings came")
                      + " without an 'id' and not recorded: without one there is no "
                      "stable key to record a posting under", incomplete=True)
        if unlisted:
            # Not `incomplete`: leaving these out is what the board itself asks, the
            # listing is whole, and a note that recurs every run must not stop this
            # employer ever closing a posting.
            self.note(_count(unlisted, "posting", "postings")
                      + " marked isListed=false, reachable only by direct link, "
                      "left out")

        if progress is not None:
            progress(len(out), len(out))
        return out


def _location(job: dict) -> str | None:
    """The posting's places as one free-text string, in the shape `places.py` reads.

    Ashby gives each place twice: ``location``, a free label the employer typed
    ("Houston, TX", "San Francisco", "Remote"), and ``address.postalAddress``, a
    structured address whose ``addressCountry`` is the one part a label often omits.
    A label without a country defeats the operator's location exclusions - backlog
    B2b: "Springfield, IL" is judged *unknown* and stays workable even when the United
    States is excluded. Only the cities in the inference table get rescued - "San
    Francisco" and "Houston" are in it, and are excluded on their own.

    So each place is written as **the label, plus the address's country when the
    label does not already name it** ("Houston, TX, United States"). Why this and not
    the alternatives:

    * label alone, as Greenhouse and Workday do with their free text: reproduces B2b
      on exactly the field that could have fixed it;
    * the structured address alone, as the sitemap adapter does with schema.org's
      same three fields: throws the label away, and the label is sometimes the only
      place stated - "Remote - EMEA" whose address is one office's country. The
      verdict is the BEST over the fragments (`profile.location_verdict`), so dropping
      the region fragment could turn a workable posting into an excluded one, which is
      the hiding direction;
    * label plus every address part: the same verdict as label plus country, with
      "Texas" beside "TX" in the digest and in the facets.

    Adding a fragment can only raise a verdict that already exists, because the best
    one wins; the one case it lowers is a place that had no verdict - *unknown*, or
    "remote, country unstated" - which is exactly B2b.

    The secondary locations get the same treatment, and the places are joined with
    "; " as the Workday and sitemap adapters do. "Remote" is added when Ashby says the
    posting is remote and no label says so already.
    """
    places = [_place(job.get("location"), job.get("address"))]
    for extra in job.get("secondaryLocations") or []:
        if isinstance(extra, dict):
            places.append(_place(extra.get("location"), extra.get("address")))
        elif isinstance(extra, str):
            places.append(_place(extra, None))
    flat = list(dict.fromkeys(p for p in places if p))
    remote = job.get("isRemote") is True or job.get("workplaceType") == "Remote"
    if remote and not any("remote" in p.lower() for p in flat):
        flat.append("Remote")
    return "; ".join(flat) or None


def _place(label, address) -> str | None:
    """One place: the label, completed with a country it does not name."""
    label = label.strip() if isinstance(label, str) else ""
    postal = _postal(address)
    country = _text(postal.get("addressCountry"))
    if label:
        # A whole-word test, not a substring one: were the country ever written as a
        # code, "US" is inside "Houston" and the country would never be added.
        if country and not re.search(rf"\b{re.escape(country)}\b", label, re.I):
            return f"{label}, {country}"
        return label
    # No label at all: the address is all there is, written as the sitemap adapter
    # writes schema.org's same fields.
    bits = [_text(postal.get(k)) for k in ("addressLocality", "addressRegion",
                                            "addressCountry")]
    return ", ".join(dict.fromkeys(b for b in bits if b)) or None


def _postal(address) -> dict:
    """``address.postalAddress`` as a dict, or an empty one.

    Measured on the primary location as ``{"postalAddress": {...}}``. A secondary
    location's ``address`` is read the same way, and also accepted when it carries the
    postal fields directly, because the shape of the secondary entries was measured
    only for which sub-keys go missing, not for how deep they sit.
    """
    if not isinstance(address, dict):
        return {}
    postal = address.get("postalAddress")
    if isinstance(postal, dict):
        return postal
    return address


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"
