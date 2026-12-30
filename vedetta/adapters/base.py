"""Adapter interface.

An adapter speaks to one hiring platform, not to one employer. That is the whole
economy of this design: one adapter reaches every employer hosted on that platform.

An adapter never decides whether a posting is interesting. It returns what the
platform said, verbatim, plus a stable key.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

# What this says has to be TRUE, because it is a claim made to the people whose
# servers we are reading, in the one place they will look.
#
# It used to end with "one request per employer per day". That was false. A Workday
# poll sends one listing request plus up to `detail_budget` detail requests - 150 on a
# normal run (`run.py`), and NO limit on a seeding run - so up to 151 per employer per
# day, and more the first time. The sitemap adapter fetches a page per advert as well.
# A quantitative promise nobody checks drifts into a lie the moment the code grows a
# budget, so what is left is only what the code actually guarantees: there is no
# concurrency anywhere in the HTTP layer, so the requests do arrive one at a time.
USER_AGENT = (
    "vedetta/0.1 (self-hosted personal job-posting monitor; "
    "requests sent one at a time)"
)

# A web browser's User-Agent, for the sources that name a browser profile in
# `identify_as` (ADR-0019). Nothing uses it unless a source asks for it by name.
#
# Copied on 2026-12-07 from Google Chrome 158 (158.0.8127.108) on Windows 10/11 x64:
# the version read from the installed browser, written in the reduced form Chrome
# itself sends, where everything after the major version is zeros. It was NOT
# captured from a request on the wire. It ages: a dated browser string becomes a
# signature of its own, and refreshing it is a release.
#
# What a profile does NOT change, so that nobody reads more into it: the `Accept`
# header, the redirects, the proxy settings, the HTTP version and the TLS handshake,
# which stays the Python client's and not a browser's. Only the User-Agent differs.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

# The closed set a source may choose from with `identify_as`. A name outside it is
# refused when the watchlist is saved and again when a poll starts; it never falls
# back to the default, because a configured identity silently not applied would be
# its own kind of quiet change.
#
# `browser-vedetta` keeps vedetta's product token at the end, so the request still
# says who is calling; `browser` does not. That makes `browser-vedetta` the one to try
# first. Nothing in this file says either of them opens anything.
DEFAULT_IDENTITY = "vedetta"
IDENTITIES = {
    "vedetta": USER_AGENT,
    "browser-vedetta": f"{BROWSER_USER_AGENT} {USER_AGENT.split()[0]}",
    "browser": BROWSER_USER_AGENT,
}

# Statuses that mean "ask again", not "the answer is no". 500/502/503/504 are a load
# balancer or an application having a moment. A 404 is absent from this set on purpose:
# asking a wrong URL three times does not make it right, and the Workday adapter reads a
# 404 as a misrecorded tenant rather than a quiet employer.
#
# 429 is here CONDITIONALLY, and `retrying` is where the condition lives. A 429 that
# carries `Retry-After` is what the comment above always assumed: the platform asking us
# to wait a stated amount, which is worth honouring. A 429 with NO `Retry-After` is
# something else, and on 18 November 2026 four Workday tenants showed what: a Cloudflare
# block page, 28,626 bytes of HTML returned with status 429, to a single request sent
# cold. Nothing was being throttled - the client was being refused; asking it twice more
# is how a polite crawler becomes a blocked one. The one exception, per adapter, once:
# `ask_again_after_bare_429`, for a platform measured answering a first request so.
RETRY_ON = frozenset({429, 500, 502, 503, 504})

# Three attempts in all. Enough to ride out the single blip that is most of what goes
# wrong when reading somebody else's careers page, and few enough that a board which
# is genuinely down costs seconds rather than minutes - forty employers polled in
# series means one slow adapter delays all the ones after it.
RETRIES = 2
BACKOFF = 1.5        # seconds before the second attempt, doubled before the third
BACKOFF_CAP = 20.0   # however long a Retry-After asks for, this is the limit


def _retry_after(response: httpx.Response) -> float | None:
    """`Retry-After` in seconds, when the platform sent a usable one.

    Honoured because 429 is a request, not an error, and ignoring it is how a polite
    crawler becomes a blocked one. Only the delta-seconds form is read - the HTTP-date
    form is rare here - and an absurd value is dropped rather than slept through.
    """
    raw = (response.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return min(seconds, BACKOFF_CAP)


@dataclass
class RawPosting:
    platform_key: str
    title: str
    location: str | None = None
    url: str | None = None
    published_at: str | None = None
    text: str = ""
    raw: dict = field(default_factory=dict)
    # "Still there, not re-read": a key from `known_keys`, emitted with no payload so
    # the posting is not taken for closed. See `Adapter.fetch`.
    resighting: bool = False

    def content_hash(self) -> str:
        blob = json.dumps(
            [self.title, self.location, self.url, self.published_at],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


class AdapterError(RuntimeError):
    """Raised for a failure that should be recorded, not swallowed."""

    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


class Adapter:
    platform: str = "base"
    # The source keys this adapter reads beyond the generic ones every source has
    # (platform, identifier, endpoint, the verification fields). The watchlist
    # validator refuses any of them on a source of another platform, by name: a key
    # the adapter never reads saves cleanly and then does nothing.
    #
    # `identify_as` is declared here, on the base, because every adapter reads it -
    # through `identify`, the first statement of each `fetch`. An adapter that
    # declares parameters of its own adds them to this set rather than replacing it.
    params: frozenset[str] = frozenset({"identify_as"})
    # The capture seam (`capture.py`). None means `client()` builds its client
    # exactly as it always has; set, it is handed to `httpx.Client` as `transport=`
    # so a poll can be recorded, and a recording replayed with no network at all.
    transport: httpx.BaseTransport | None = None
    # The keys of ``known_keys`` whose posting is still open - not yet closed by
    # `run.close_missing` - set by the runner per poll beside ``known_keys``. None,
    # every caller but the runner, means not given: every known key is taken as open.
    # Read only where a posting absent from the listing matters because an `ok` poll
    # would close it (Eightfold's top-of-board check, `eightfold._list`); never for
    # "still there, not re-read", which stays on ``known_keys``, closed keys included,
    # so that a closed posting coming back is re-sighted and reopened.
    open_keys: set[str] | None = None

    def __init__(self, timeout: float = 25.0):
        self.timeout = timeout
        # Things that went oddly without going wrong. An adapter appends to this and
        # the caller records it against the poll, which is how a listing that was
        # demonstrably short gets reported without being called a failure.
        #
        # The alternative was to raise, and that is what the Workday adapter used to
        # do for a board one posting shorter than its own declared total: a large
        # board that changed while being read. The postings were thrown away over it
        # and the digest said "1 source failing", which is how a reader learns to
        # stop reading the failures.
        self.notes: list[str] = []
        # Whether the listing itself is in doubt. Separate from the notes, and the
        # distinction is load-bearing: the caller refuses to close any posting for a
        # source whose listing was incomplete, because a posting absent from a short
        # listing may still be open.
        #
        # The first version had only the notes, and inferred incompleteness from any
        # note existing. The sitemap adapter then reported, correctly and on every
        # run, that it had chosen one of two translated sitemaps - a complete listing
        # with something worth saying about it - and Example Alder would never have
        # closed a posting again.
        self.incomplete = False
        self.refusals: list[str] = []
        self._refusal_note: int | None = None
        # The `cf-mitigated` values of the refusals that carried one, in order.
        self.challenges: list[str] = []
        self.deferrals: list[str] = []
        self._deferral_note: int | None = None
        # The `_retry_note` sentences of the requests `retrying` recorded, by how they
        # ended: last answer 200, or another answer kept. See `_retried`.
        self.retries_200: list[str] = []
        self.retries_other: list[str] = []
        self._retry_note_at: int | None = None
        # Which profile of IDENTITIES this adapter's requests go out under. None until
        # `identify(source)` is called, and `client()` refuses to build anything
        # while it is None: forgetting the call is a loud poll error, never a quiet
        # fall-back to the default. State on the instance rather than an argument to
        # `client`, because an adapter is built fresh for every source and the
        # suite's stand-ins replace `client` with a callable that takes none.
        self.identity: str | None = None
        # The line `client()` wrote into `notes` for a non-default profile, kept so
        # a caller that does not read `notes` - re-read - can still say it.
        self.identity_note: str | None = None
        # How the poll went, as a line apart from `notes` (`with_trace`): stored with
        # the poll's note, never mailed. None but on an adapter that writes one
        # (Eightfold's `walk:`). The runner reads it with getattr: stand-ins have none.
        self.trace: str | None = None

    def identify(self, source: dict) -> None:
        """Choose the profile this source's requests are sent under.

        Absent (or null) means the default. Anything else must be a name in
        IDENTITIES, or nothing is sent at all: the watchlist is not validated on the
        run path, so a hand-edited name reaches here unchecked, and reading a name
        nobody recognises as the default would apply an identity nobody chose.
        """
        name = source.get("identify_as")
        if name is None:
            name = DEFAULT_IDENTITY
        if not isinstance(name, str) or name not in IDENTITIES:
            raise AdapterError(
                f"identify_as {name!r} is not a profile this build knows - the valid "
                f"names are {', '.join(IDENTITIES)}. Nothing was sent: an unknown "
                f"name is refused rather than read as the default")
        self.identity = name

    def refused(self, what: str, challenge: str | None = None) -> None:
        """A request refused outright, summed up into ONE note rather than many.

        Two reasons it works this way and not by adding a note each time.

        A Workday board whose detail documents are being refused produces one of these
        PER ADVERT. A real poll of Example Spruce wrote six copies of the same
        sentence, 1,100 characters for one fact, and this module argues in three other
        comments that a notice nobody finishes reading is worse than none at all.

        And it lands in `self.notes` rather than in a method of its own because
        `notes` is the whole surface the caller touches - the suite's stand-in adapters
        implement `notes` and `incomplete` and nothing else, by design, and a new
        method here would break twenty-four of them while testing nothing extra. The
        same reasoning the `retrying` docstring gives for taking a callable.

        `challenge` is the response's `cf-mitigated` value when it had one
        (`_challenge`). The note then says, once however many refusals it sums, that
        the answer was a bot challenge; without one the sentence is what it was.
        """
        self.refusals.append(what)
        if challenge is not None:
            self.challenges.append(challenge)
        n = len(self.refusals)
        examples = ", ".join(self.refusals[:2])
        rest = f" and {n - 2} more" if n > 2 else ""
        if n == 1:
            subject, tail = "1 request was", "it was"
        else:
            subject, tail = f"{n} requests were", "they were"
        said = f"{subject} refused with 429 and no Retry-After"
        if self.challenges:
            which = ("answered with" if len(self.challenges) == n
                     else f"{len(self.challenges)} of them with")
            said += f", {which} {_challenged(self.challenges[0])}"
        line = f"{said}, so {tail} not asked again: {examples}{rest}"
        if self._refusal_note is None:
            self._refusal_note = len(self.notes)
            self.notes.append(line)
        else:
            self.notes[self._refusal_note] = line

    def deferred(self, where: str, budget: int) -> None:
        """A new posting left out because the detail budget was spent, in ONE note.

        Built like `refused()` and for the same two reasons: a board past its budget
        defers one posting per entry, and the note has to stay one line; and it lands
        in `self.notes` because that is the whole surface the caller reads.

        It sets `incomplete`: a posting left out is absent from this poll and may be
        open, so the poll is `partial` and nothing of this employer is closed on it
        (D27). A first reading has no budget (`run.poll`), so it never defers.
        """
        self.deferrals.append(where)
        self.incomplete = True
        n = len(self.deferrals)
        examples = ", ".join(self.deferrals[:2])
        rest = f" and {n - 2} more" if n > 2 else ""
        subject, tail = (("1 advert was", "it") if n == 1
                         else (f"{n} adverts were", "them"))
        line = (f"{subject} not read and not recorded on this poll: the detail budget "
                f"of {budget} was spent. Nothing of this employer was closed on this "
                f"poll; a later poll reads {tail}: {examples}{rest}")
        if self._deferral_note is None:
            self._deferral_note = len(self.notes)
            self.notes.append(line)
        else:
            self.notes[self._deferral_note] = line

    def note(self, message: str, incomplete: bool = False) -> None:
        """Record something that went oddly without going wrong.

        `incomplete=True` also says the listing cannot be trusted to be the whole
        board, which is a statement about what may be concluded from an absence, not
        about severity.
        """
        self.notes.append(message)
        if incomplete:
            self.incomplete = True

    def client(self) -> httpx.Client:
        """The one place a request's headers are set, and so the one place a
        non-default identity is written down: the record and the wire cannot
        disagree when the same line builds both.

        The note is written once per adapter, and an adapter is one source's poll.
        It names the profile and the exact string sent, and nothing else - not
        "not as vedetta", which would be false for `browser-vedetta`.
        """
        if self.identity is None:
            raise AdapterError(
                "client() was called before identify(source): the profile to send "
                "under was never chosen, so nothing was sent")
        user_agent = IDENTITIES[self.identity]
        if self.identity != DEFAULT_IDENTITY and self.identity_note is None:
            self.identity_note = (
                f"requests sent under the identify_as profile '{self.identity}', not "
                f"the default - User-Agent: {user_agent}")
            self.note(self.identity_note)
        # Passed only when set: unset, the constructor gets what it always had.
        extra = {} if self.transport is None else {"transport": self.transport}
        if self.on_request is not None:     # the runner's sign of life, per request
            extra["event_hooks"] = {"request": [lambda _request: self.on_request()]}
        return httpx.Client(
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            follow_redirects=True,
            timeout=self.timeout,
            **extra,
        )

    @staticmethod
    def _retry_note(what: str, shrugged_off: list[str], response) -> str:
        """What the record should say about a request that took more than one attempt.

        It used to say "the retry is what produced this listing" in every case, which
        is false whenever the attempts ran out. On 18 November 2026 a real poll of
        Example Spruce wrote exactly that about seven adverts whose three attempts had
        each answered 429: the note claimed a rescue that never happened, in the one
        place a reader goes to find out whether a board can be trusted.

        So the claim is now made only when the last answer is one the caller can use.
        """
        tried = ", ".join(shrugged_off)
        if response.status_code == 200:
            return (f"{what} answered {tried} before answering 200; the retry is what "
                    f"produced this listing")
        return (f"{what} answered {tried} and then {response.status_code}; "
                f"the attempts were spent and this is the answer we kept")

    def _retried(self, sentence: str, answered_200: bool) -> None:
        """A retried request `retrying` recorded, summed up into ONE note per poll.

        Built like `refused()` and for its reasons. A detail read goes through
        `retrying` for every new posting, so a board that flaps wrote one note per
        advert: about 150 notes and 16 KB in a single `source_poll.note` at the
        production budget, a notice nobody finishes reading. And it lands in
        `self.notes` because that is the whole surface the caller reads.

        One request reads as its own `_retry_note` sentence, as it always did. Two or
        more are counted, and the two kinds `_retry_note` tells apart are counted
        apart and never merged: the claim that a retry produced the answer is made
        only inside the quoted sentence of a request whose last answer was 200, the
        first of that kind, never as a count of requests that all ran out. The note
        holds only what was recorded here: a refusal has its own note, a request
        whose last attempt raised leaves no retry note, and the unsaid re-ask is not
        counted.
        """
        (self.retries_200 if answered_200 else self.retries_other).append(sentence)
        r, k = len(self.retries_200), len(self.retries_other)
        n = r + k
        if n == 1:
            line = sentence
        else:
            examples = "; ".join(kind[0] for kind in (self.retries_200,
                                                      self.retries_other) if kind)
            line = (f"{n} retried requests are summed here: {r} answered 200 on a "
                    f"retry, {k} kept an answer that was not 200. For example: "
                    f"{examples}")
        if self._retry_note_at is None:
            self._retry_note_at = len(self.notes)
            self.notes.append(line)
        else:
            self.notes[self._retry_note_at] = line

    def retrying(self, send, what: str, retries: int = RETRIES) -> httpx.Response:
        """Call ``send()`` again if what came back looks transient.

        Why this exists: a single dropped connection or one 503 from a load balancer
        was enough to fail a whole source for the day. The poll was recorded as an
        error, the employer appeared in the digest as failing, and `close_missing`
        would not retire any of its postings - all because of a blip that would have
        gone away on a second attempt a second and a half later. Reading somebody
        else's careers page is brittle by nature; not retrying made every brittle
        moment a reported fault, which is the fastest way to teach the reader to stop
        reading the faults.

        What it deliberately does NOT do:

        * It does not retry a status that will not change. See ``RETRY_ON``.
        * It does not hide what happened. A request that took more than one attempt
          and came back with an answer is recorded in the poll's one retry note
          (`_retried`), which counts those that answered 200 apart from those that
          kept another answer, so "that board is flaky" is something the record can
          show rather than something the reader has to remember. Two exceptions: the
          poll's first re-ask after a bare 429 that was answered 200 goes unsaid
          (`_worth_saying`), and a request refused on a bare 429 is in the refusal
          note (`refused`) instead.
        * It does not mark the listing incomplete. A retry that worked produced the
          whole answer, and setting ``incomplete`` would stop this source ever
          closing a posting again.

        A response whose status is still unacceptable after the last attempt is
        **returned**, not raised on, so the caller keeps deciding what each status
        means - the Workday adapter's 404 message is about a misrecorded tenant and
        belongs with the adapter, not here.

        ``send`` is a callable rather than a method and a URL on purpose. The caller
        writes the request it was already writing - ``lambda: client.post(...)`` - so
        the client is used exactly as before, which keeps the suite's stand-in clients
        working: they implement the verbs their adapter calls and nothing else, and a
        helper that reached for ``client.request`` would break every one of them while
        testing nothing extra. ``what`` is for the note, not for the request.
        """
        delay = BACKOFF
        shrugged_off: list[str] = []
        for attempt in range(retries + 1):
            last = attempt == retries
            try:
                response = send()
            except httpx.HTTPError as exc:
                if last:
                    raise AdapterError(f"transport: {type(exc).__name__}") from exc
                shrugged_off.append(type(exc).__name__)
                wait = delay
            else:
                if last or response.status_code not in RETRY_ON:
                    if shrugged_off and self._worth_saying(shrugged_off, response):
                        self._retried(self._retry_note(what, shrugged_off, response),
                                      response.status_code == 200)
                    return response
                asked_to_wait = _retry_after(response)
                if response.status_code == 429 and asked_to_wait is None:
                    challenge = _challenge(response)
                    # An adapter whose platform answers a session's first request with
                    # a bare 429 - no Retry-After, no bot challenge - and 200 on the
                    # next sets `ask_again_after_bare_429`: asked once more, after it.
                    if (self.ask_again_after_bare_429 is not None and challenge is None
                            and self.BARE_429 not in shrugged_off):
                        shrugged_off.append(self.BARE_429)
                        self._waited(self.ask_again_after_bare_429)
                        time.sleep(self.ask_again_after_bare_429)
                        continue
                    # Otherwise a refusal, not a throttle (RETRY_ON): the status is
                    # returned as the last attempt would have returned it, and the
                    # note is written even on the first attempt - for a detail that
                    # swallows a non-200 it is the only trace of a refused advert.
                    self.refused(
                        what + (f" (after {', '.join(shrugged_off)})"
                                if shrugged_off else ""),
                        challenge=challenge)
                    return response
                shrugged_off.append(f"HTTP {response.status_code}")
                wait = asked_to_wait or delay

            self._waited(wait)
            time.sleep(wait)
            delay = min(delay * 2, BACKOFF_CAP)

        # Unreachable: the loop either returns or raises on its last pass. Spelled out
        # so a future change to the range cannot fall off the end returning None.
        raise AdapterError("retry loop ended without a response")

    def status_error(self, response) -> AdapterError:
        """The error for a response whose status the adapter does not accept.

        `HTTP <status>`, exactly as the adapters always raised it - and, when the
        response was a bot challenge (`cf-mitigated`), what it was, so the poll's own
        error says it and not only its note. Any status: a 403 challenge is the same
        refusal as a 429 one.
        """
        text = f"HTTP {response.status_code}"
        challenge = _challenge(response)
        if challenge is not None:
            text += f": {_challenged(challenge)}"
        return AdapterError(text, http_status=response.status_code)

    def fetch(self, source: dict, known_keys: set[str] | None = None,
              detail_budget: int | None = None,
              progress=None) -> list[RawPosting]:  # pragma: no cover
        """Return one posting per opening on this source.

        The first statement is ``self.identify(source)``. Without it ``client()``
        refuses to build a client, so a forgotten call fails the poll loudly.

        ``known_keys`` are the platform keys already recorded for this source. An
        adapter that has to fetch a second request per posting to get its text uses
        this to avoid re-reading what it already knows, emitting a minimal entry
        instead so the posting is not mistaken for closed.

        That minimal entry is a **re-sighting**, and it is said with the flag:
        ``RawPosting(platform_key=key, title="", url=url, resighting=True)``. The
        runner then keeps the posting open, creates nothing, and carries the previous
        content hash forward instead of hashing the empty payload. Only flag a key
        that is in ``known_keys``: a re-sighting the database has no record of
        cannot become a posting, and is dropped with a note on the poll.

        An empty title does **not** mean re-sighting. It used to, implicitly, and a
        real new posting served without a title vanished with no trace. Now a
        non-flagged item with an empty title is dropped with a note on the poll too:
        a posting cannot be created without a title, but its absence is reported.

        ``text`` is what the body rules and the skill matcher read. Left empty, they
        read the title instead - so an adapter that has the advert text should put
        title, location and text together here, as the existing ones do.

        ``detail_budget`` caps how many of those second requests one run may make.
        ``None`` means no cap, which is what a first pass over a source wants: a cap
        there would leave the remainder to arrive as "new" tomorrow and be mailed as
        news when it is in fact history.

        Past the budget a **new** posting is left out and declared with
        ``self.deferred(url, detail_budget)``, never emitted from the listing alone, and
        the poll is ``partial``: nothing of the employer closes on it. Recorded from its
        listing, it would be judged on title and location alone - a body rule never
        fires on a text never read - and would not be new again when its advert is. Left
        out, it is new when read, and recorded whole through the first-sight path.

        Two more rules of the contract, about what is NOT returned. A response in a
        shape this adapter does not read **raises** ``AdapterError``: it never returns
        an empty list, because an empty list is a valid answer that means "no openings"
        and the poll would be recorded as an empty board. And an entry the adapter
        leaves out, because it has no key or cannot be read, is **counted in a note**
        and never skipped in silence; when the leftovers are the whole listing, that
        is the same case as a shape the adapter does not read, and it raises.

        ``progress`` is called as ``progress(done, total, what)`` while the adapter
        works. It matters on the slow ones: a source with 465 detail pages to read
        otherwise reports nothing for twenty minutes, which from outside is
        indistinguishable from being stuck.

        An adapter whose listing already carries everything ignores all three.
        """
        raise NotImplementedError

    def _waited(self, seconds: float) -> None:
        """Told of each wait `retrying` makes before asking again, just before it
        sleeps. Does nothing here; an adapter that accounts for its time overrides it
        (Eightfold's trace). The sleep is not in it, so no override can change it."""

    # Seconds to wait before asking ONCE more after a 429 that carries neither
    # `Retry-After` nor `cf-mitigated` (`retrying`). None - every adapter but one -
    # keeps the rule of RETRY_ON: such a 429 is a refusal and is not asked again.
    # Set by an adapter whose platform was measured answering exactly that to the
    # first request of a session and 200 to the same request seconds later; a
    # second bare 429 is still a refusal, with the refusal note.
    ask_again_after_bare_429: float | None = None
    # How that one re-ask is written in `retrying`'s account - apart from the "HTTP 429"
    # of a 429 that did carry Retry-After, so the two cannot be taken for each other.
    BARE_429 = "HTTP 429 with no Retry-After"

    # Set once a poll's first bare-429-then-200 has gone unsaid (`_worth_saying`).
    # Per poll: the runner builds an adapter for each poll.
    _bare_429_hidden = False

    def _worth_saying(self, shrugged_off: list[str], response) -> bool:
        """Whether a request that took more than one attempt leaves a note. Always,
        except for the FIRST time in a poll that the re-ask after a bare 429 is the
        whole story and it was answered 200: the platform that needs it does that to
        every poll's first request, and a daily line saying so would teach the reader
        to skip the notes. The capture still holds both exchanges. A second such
        re-ask in one poll is said - a session lost mid-poll would otherwise cost a
        wait per request with no trace. Always true of an adapter that does not
        re-ask: only the re-ask writes BARE_429."""
        if shrugged_off == [self.BARE_429] and response.status_code == 200:
            if not self._bare_429_hidden:
                self._bare_429_hidden = True
                return False
        return True

    # Called before every request this adapter's client sends. None - every adapter
    # outside a run - changes nothing. Set by the runner, per poll, to the run lock's
    # `tick`: a sign of life from inside the longest silent stretch a run has, an
    # adapter working through a listing or its adverts. It may raise to stop the poll
    # (`runlock.LockLost`): the request is then not sent.
    on_request: Callable[[], None] | None = None


_WS = re.compile(r"\s+")
_BRACKET_SUFFIX = re.compile(r"\s*[\(\[][^)\]]{0,40}[\)\]]\s*$")
_GENDER_TAG = re.compile(r"\s*\(?\b[mwfdxh](?:\s*/\s*[mwfdxh]){1,3}\b\)?", re.I)
_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)


def normalise(value: str | None) -> str:
    """Conservative normalisation for reconciliation.

    Strips the gender tags that the census showed are everywhere in European
    postings -- (m/f/d), (x/f/m) -- plus one trailing bracketed suffix, punctuation
    and case. Deliberately conservative: when in doubt the caller keeps two postings
    and flags one, because merging wrongly hides a posting and hiding is the failure
    this project exists to prevent.
    """
    if not value:
        return ""
    text = _GENDER_TAG.sub(" ", value)
    text = _BRACKET_SUFFIX.sub("", text)
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip().lower()


# The response header a CDN sets when what it served was a bot challenge, not the page.
# Measured on 2026-12-08 on real captures: every refused first request of seven polls
# on one platform, over two runs, was a 429 with no Retry-After, about 28.7 kB of
# text/html, `server: cloudflare` and `cf-mitigated: challenge`. That is the CDN
# saying it refused this address or client - not a rate limit, and nothing waiting
# would change - so the record says so instead of only naming the status.
CHALLENGE_HEADER = "cf-mitigated"
# How much of its value a note quotes. It comes from the network: capped, and stripped
# of anything that is not printable, so it cannot break a line of the digest.
CHALLENGE_QUOTE = 40


def _challenge(response) -> str | None:
    """The `cf-mitigated` value, cleaned and capped, or None when it is absent or empty.

    The name is compared case-insensitively by hand rather than through httpx's own
    mapping, so a stand-in response with plain-dict headers is read the same way."""
    for name, value in (getattr(response, "headers", None) or {}).items():
        if str(name).lower() == CHALLENGE_HEADER:
            text = "".join(ch for ch in str(value) if ch.isprintable()).strip()
            if not text:
                # Present but empty says nothing about what the answer was.
                return None
            if len(text) > CHALLENGE_QUOTE:
                text = text[:CHALLENGE_QUOTE] + "..."
            return text
    return None


def _challenged(value: str) -> str:
    return (f"a bot challenge (response header {CHALLENGE_HEADER}: \"{value}\") - a "
            f"refusal of this address or client, not a request to wait")


# A trace (`Adapter.trace`) is stored as the last "; "-separated part of
# `source_poll.note` and kept out of everything mailed: the digest, live or rebuilt,
# and the run's progress lines. A part is taken for one only when it is the whole of
# this grammar, so a note can never lose a sentence to it; a trace that drifted from
# the grammar would show in the email, the loud way to be wrong. It holds no "; ".
TRACE_PREFIX = "walk: "
_TRACE_RUNS = r"(?:none|-?\d+ x\d+(?:, -?\d+ x\d+)*(?:, \.\.\. \d+ more runs?)?)"
TRACE_GRAMMAR = re.compile(
    rf"{TRACE_PREFIX}\d+ listing pages? read(?: \(\d+ before the restart, \d+ after\))?"
    rf" in \d+ s \| counts {_TRACE_RUNS}(?: then {_TRACE_RUNS})* \| \d+ retry "
    rf"waits?, \d+ s \| \d+ adverts? read in \d+ s")


def with_trace(note: str | None, trace: str | None) -> str | None:
    """What `source_poll.note` stores: the note, then the trace."""
    return "; ".join(part for part in (note, trace) if part) or None


def split_trace(stored: str | None) -> tuple[str | None, str | None]:
    """A stored note as (what is mailed, the trace): the inverse of `with_trace`, the
    one place a trace is told from a note."""
    if not stored:
        return stored, None
    head, _sep, last = stored.rpartition("; ")
    if TRACE_GRAMMAR.fullmatch(last):
        return head or None, last
    return stored, None
