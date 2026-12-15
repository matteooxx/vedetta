"""Record what a poll said on the wire, and replay it with no network.

Why this exists: a repair to an adapter has to be shown not to change what the
adapter makes of the answers it already gets. Polling the employer again proves
nothing - the board has moved since - and costs one more request to somebody else's
server. A capture freezes one poll whole: the inputs the adapter was given, every
request and answer, and what the adapter made of them. `replay` runs the CURRENT
adapter on the same answers and says whether it makes exactly the same thing.

The seam is `Adapter.transport` (`base.py`): when it is set, `client()` hands it to
`httpx.Client`. Nothing else in an adapter knows a capture is happening.

Three rules this module keeps, each because breaking it would make replay lie:

* A request that was never recorded raises `ReplayMiss`, which is NOT an httpx
  exception and NOT an `AdapterError`. The adapters swallow both in places - the
  sitemap's robots.txt and job pages catch `httpx.HTTPError`, `retrying` turns it
  into `AdapterError`, and the Workday and SmartRecruiters detail fetches swallow
  that - so a miss of either type would replay a wrong shape as a quiet success.
* Recordings are keyed by method, URL and the SHA-256 of the request body, and
  served in the order they were recorded. The body is part of the key because
  Workday's listing pages are POSTs to one URL that differ only in their body; the
  order covers retries, which ask the same question more than once.
* Response bytes are recorded as they came off the wire, before any decoding, and
  replayed with the original headers, so the client decodes them exactly as it did.

What a capture stores, per exchange: the method, the URL with its query string, the
request BODY (base64), the status, the response headers in full - Set-Cookie
included, but with its VALUE replaced by `REDACTED` at record time, since nothing in
replay reads it and a session cookie has no business being kept at rest - and the
response bytes. It stores NO request headers: the User-Agent follows from the
source's `identify_as`, which the capture keeps in its `source`. A transport failure
is stored as its class name and message.

Cookie state is NOT replayed. The placeholder is not a well-formed cookie, so on
replay the client may hold a cookie named after it and send it back on later
requests. Request headers are not part of the replay key, so nothing matched or
compared can see it. The Eightfold board does depend on a session cookie, set on its
first 200: its captures replay exactly, but replay cannot prove the cookie is kept -
test_the_whole_poll_is_one_client_and_costs_one_refusal does.

Captures hold real employer data. They are written with `CAPTURE_SUFFIX`, which the
repository's `.gitignore` ignores wherever the file lands.

Imports: the standard library, httpx and the sibling modules only (contract rule 5).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import httpx

from .base import AdapterError

# The one name pattern every capture file has, and the one `.gitignore` ignores.
CAPTURE_SUFFIX = ".vedetta-capture.json"
FORMAT = 1
# What a recorded Set-Cookie header holds instead of its value.
REDACTED = "[redacted at record time]"
PROBE_NAME = ".vedetta-record-probe"

# What is compared per item, in this order. `key` is the identity, not a field.
ITEM_FIELDS = ("resighting", "title", "location", "url", "published_at", "text",
               "raw", "content_hash")
# Workday turns "Posted 3 Days Ago" into a date counted from the day the adapter
# runs (`workday._posted_on`), so on another day these two differ by construction.
RELATIVE_DATE_FIELDS = {"workday": ("published_at", "content_hash")}
FIRST_KEYS = 10


class NotReplayable(Exception):
    """A capture that cannot be replayed faithfully.

    Deliberately a plain `Exception`: not httpx's, not `AdapterError`, not
    `ValueError` - every one of those is caught somewhere inside an adapter.
    """


class ReplayMiss(NotReplayable):
    """The adapter asked something the capture never recorded."""

    def __init__(self, method: str, url: str, body_sha256: str, recorded: int = 0):
        self.method = method
        self.url = url
        self.body_sha256 = body_sha256
        self.recorded = recorded
        if recorded:
            detail = (f"asked more often than recorded ({recorded} recorded, all "
                      f"already served)")
        else:
            detail = "never recorded"
        super().__init__(f"{method} {url} (request body sha256 {body_sha256[:12]}): "
                         f"{detail}")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _b64(content: bytes) -> str:
    return base64.b64encode(content).decode("ascii")


class RecordingTransport(httpx.BaseTransport):
    """Sends through a real `httpx.HTTPTransport` and writes down every exchange.

    `inner` is for the suite, which records against a `MockTransport`; left out, the
    real transport is built on first use and rebuilt if a client closed it, because
    closing a client closes its transport.
    """

    def __init__(self, inner: httpx.BaseTransport | None = None):
        self._given = inner
        self._inner = inner
        self.exchanges: list[dict] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._inner is None:
            self._inner = httpx.HTTPTransport()
        body = request.read()
        entry: dict = {
            "method": request.method,
            "url": str(request.url),
            "request_body": _b64(body),
            "request_body_sha256": _sha256(body),
        }
        try:
            response = self._inner.handle_request(request)
            try:
                # The stream, not `read()`: these are the bytes as they came off the
                # wire, before any content-encoding is undone.
                raw = b"".join(response.stream)
            finally:
                response.close()
        except Exception as exc:
            entry["exception"] = type(exc).__name__
            entry["message"] = str(exc)
            self.exchanges.append(entry)
            raise
        headers = response.headers.multi_items()
        entry["status"] = response.status_code
        # The client gets the real headers; only the stored copy loses the cookie.
        entry["headers"] = [[k, REDACTED if k.lower() == "set-cookie" else v]
                            for k, v in headers]
        entry["body"] = _b64(raw)
        self.exchanges.append(entry)
        return httpx.Response(response.status_code, headers=headers, content=raw,
                              extensions=_kept_extensions(response))

    def close(self) -> None:
        if self._inner is not None:
            self._inner.close()
        if self._given is None:
            self._inner = None


def _kept_extensions(response: httpx.Response) -> dict:
    return {k: response.extensions[k] for k in ("http_version", "reason_phrase")
            if k in response.extensions}


class ReplayTransport(httpx.BaseTransport):
    """Serves recorded exchanges, and nothing else. It never opens a socket."""

    def __init__(self, exchanges: list[dict]):
        self._queues: dict[tuple[str, str, str], deque] = {}
        self._recorded: dict[tuple[str, str, str], int] = {}
        for entry in exchanges:
            key = (entry["method"], entry["url"], entry["request_body_sha256"])
            self._queues.setdefault(key, deque()).append(entry)
            self._recorded[key] = self._recorded.get(key, 0) + 1

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        body_sha = _sha256(request.read())
        key = (request.method, str(request.url), body_sha)
        queue = self._queues.get(key)
        if not queue:
            raise ReplayMiss(request.method, str(request.url), body_sha,
                             self._recorded.get(key, 0))
        entry = queue.popleft()
        if "exception" in entry:
            raise _recorded_exception(entry, request)
        return httpx.Response(entry["status"], headers=entry["headers"],
                              content=base64.b64decode(entry["body"]))


    def unconsumed(self) -> list[tuple[str, str]]:
        """(method, url) of every recorded exchange that was never asked for.

        A repair that sends fewer requests and still yields the same items is a
        change, and replay has to say so rather than call it identical.
        """
        return [(e["method"], e["url"]) for queue in self._queues.values()
                for e in queue]


def _recorded_exception(entry: dict, request: httpx.Request) -> Exception:
    """The transport failure that was recorded, raised again as the same class."""
    cls = getattr(httpx, entry["exception"], None)
    if isinstance(cls, type) and issubclass(cls, httpx.RequestError):
        return cls(entry.get("message", ""), request=request)
    return NotReplayable(
        f"{entry['method']} {entry['url']} failed with {entry['exception']} when it "
        f"was recorded, which is not an httpx request error and cannot be raised "
        f"again faithfully")


# ------------------------------------------------------------------------ the file
def capture_name(run_id: int, source: dict) -> str:
    """One file per source per run. Ends in CAPTURE_SUFFIX, always."""
    return f"run-{run_id}-source-{source['id']}-{source['platform']}{CAPTURE_SUFFIX}"


def item_record(item) -> dict:
    return {
        "key": item.platform_key,
        "resighting": item.resighting,
        "title": item.title,
        "location": item.location,
        "url": item.url,
        "published_at": item.published_at,
        "text": item.text,
        "raw": item.raw,
        "content_hash": item.content_hash(),
    }


def error_record(exc: BaseException | None) -> dict | None:
    if exc is None:
        return None
    # `http_status` because the poll stores it: two errors with one message and two
    # statuses are two different answers.
    return {"type": type(exc).__name__, "message": str(exc),
            "http_status": getattr(exc, "http_status", None)}


def result_record(items, adapter, error: BaseException | None) -> dict:
    """What the adapter made of the exchanges, as JSON would hold it."""
    record = {
        "items": [item_record(i) for i in (items or [])],
        "notes": list(adapter.notes),
        "incomplete": bool(adapter.incomplete),
        "error": error_record(error),
    }
    # Through JSON and back, so a stored result and a replayed one are compared in
    # the same form: a tuple and a list are not different answers.
    return json.loads(json.dumps(record, ensure_ascii=False))


class Recorder:
    """What `run.poll` is given to record a poll. `inner` is for the suite only."""

    def __init__(self, directory: str | Path, inner: httpx.BaseTransport | None = None):
        self.directory = Path(directory)
        self.inner = inner
        self.written: list[Path] = []

    def attach(self, adapter) -> RecordingTransport:
        transport = RecordingTransport(self.inner)
        adapter.transport = transport
        return transport

    def write(self, run_id: int, source: dict, known_keys, detail_budget,
              captured_on: str, transport: RecordingTransport, items, adapter,
              error: BaseException | None,
              refused: BaseException | None = None) -> Path:
        """`result` is always the adapter's own output. `refused` is the runner's
        guard refusing that output; it is kept apart, in `guard`, so that replay -
        which compares `result` only - can still find the adapter unchanged."""
        document = {
            "format": FORMAT,
            "captured_on": captured_on,
            "source": source,
            "known_keys": sorted(known_keys) if known_keys is not None else None,
            # An input of the poll like the two around it (`Adapter.open_keys`).
            # Absent from captures made before it existed: replayed as not given.
            "open_keys": (sorted(opened) if (opened := getattr(
                adapter, "open_keys", None)) is not None else None),
            "detail_budget": detail_budget,
            "exchanges": transport.exchanges,
            "result": result_record(items, adapter, error),
            "guard": error_record(refused),
        }
        # Serialised BEFORE the file is opened, so a value JSON cannot hold raises
        # here and leaves no half-written capture behind.
        text = json.dumps(document, ensure_ascii=False, indent=1)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / capture_name(run_id, source)
        # "x": a capture is never overwritten. `prepare_directory` refuses a
        # directory that already holds captures, so a clash here is a surprise and
        # is said loudly.
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(text)
        self.written.append(path)
        return path


def prepare_directory(directory: str | Path) -> str | None:
    """Make `directory` ready for a record run, BEFORE anything is polled.

    Returns why it cannot be used, or None. A capture that fails to write happens
    after its poll is committed, so it would abort the run halfway with the run row
    left `running` and the later sources never polled. Everything that can be
    known beforehand is checked here instead: the directory exists, a file can be
    created and deleted in it, and it holds no capture already.
    """
    directory = Path(directory)
    probe = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # A unique name, not a fixed one: a probe left behind by an earlier run that
        # died between creating and deleting it must not read as "not writable".
        handle, probe = tempfile.mkstemp(prefix=PROBE_NAME, dir=directory)
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write("probe")
    except OSError as exc:
        return f"{directory} is not a writable directory: {exc}"
    finally:
        if probe is not None:
            try:
                os.unlink(probe)
            except OSError:
                # Not a reason to refuse: the directory was proven writable, and a
                # stray probe is neither a capture nor ever read as one.
                pass
    existing = sorted(p.name for p in directory.glob(f"*{CAPTURE_SUFFIX}"))
    if existing:
        return (f"{directory} already holds {len(existing)} capture(s), e.g. "
                f"{existing[0]}; record into an empty directory, so that no capture "
                f"is overwritten and replay reads one run")
    return None


# ------------------------------------------------------------------------- replay
@dataclass
class ReplayOutcome:
    name: str
    status: str            # "identical", "differs", "not replayable"
    details: list[str] = field(default_factory=list)
    # Only with a guard (`replay --guard`): its verdict on the replayed items,
    # whether the poll would have been refused by it, and whether it would have been
    # let through but recorded `partial` (R3) - two different things, counted apart.
    guard: str | None = None
    guard_trips: bool = False
    guard_marks: bool = False
    # Guard rules that could not be evaluated here, by name: R4, which needs the
    # source's history, and a replay has no database. Neither a trip nor a mark.
    guard_unevaluated: tuple = ()
    # (items, error) as the replay produced them, for the guard. Not compared.
    replayed: tuple = field(default=(None, None), repr=False, compare=False)


def _by_key(items: list[dict], skip) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for item in items:
        kept = {f: item.get(f) for f in ITEM_FIELDS if f not in skip}
        grouped.setdefault(item.get("key"), []).append(kept)
    return grouped


def compare(stored: dict, replayed: dict, skip=()) -> list[str]:
    """Every difference between two results, empty when they are exactly equal
    (fields in `skip` aside). Lists at most FIRST_KEYS keys."""
    lines: list[str] = []
    s_items, r_items = stored.get("items", []), replayed.get("items", [])
    s_keys, r_keys = _by_key(s_items, skip), _by_key(r_items, skip)
    if s_keys != r_keys or len(s_items) != len(r_items):
        order = list(s_keys) + [k for k in r_keys if k not in s_keys]
        differing: list[tuple[str, str]] = []
        for key in order:
            a, b = s_keys.get(key, []), r_keys.get(key, [])
            if a == b:
                continue
            if not a:
                what = "only in the replay"
            elif not b:
                what = "missing from the replay"
            elif len(a) != len(b):
                what = f"appears {len(a)} time(s) stored, {len(b)} replayed"
            else:
                fields = sorted({f for x, y in zip(a, b) for f in x if x[f] != y.get(f)},
                                key=ITEM_FIELDS.index)
                what = ", ".join(fields)
            differing.append((str(key), what))
        lines.append(f"{len(differing)} key(s) differ ({len(s_items)} items stored, "
                     f"{len(r_items)} replayed)"
                     + (f"; the first {FIRST_KEYS}:" if len(differing) > FIRST_KEYS
                        else ":"))
        for key, what in differing[:FIRST_KEYS]:
            lines.append(f"  {key}: {what}")
    else:
        stripped = [{f: i.get(f) for f in ("key",) + ITEM_FIELDS if f not in skip}
                    for i in s_items]
        replayed_stripped = [{f: i.get(f) for f in ("key",) + ITEM_FIELDS
                              if f not in skip} for i in r_items]
        if stripped != replayed_stripped:
            lines.append("the same items, in a different order")
    for name in ("notes", "incomplete", "error"):
        if stored.get(name) != replayed.get(name):
            lines.append(f"{name}: stored {_short(stored.get(name))}, "
                         f"replayed {_short(replayed.get(name))}")
    return lines


def _short(value, limit: int = 300) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "..."


def _guard_verdict(guard, items, error, known) -> tuple[str, bool, bool, tuple]:
    """What `guard` - the runner's own check, passed in - says of the replayed items:
    (verdict, trips, marks, unevaluated). `trips`: the runner would record an error.
    `marks`: it would record the items, and the poll `partial`. `unevaluated`: the
    rules it could not judge without a database.

    Passed in rather than imported: it is vedetta's side of the boundary
    (`vedetta/boundary.py`), and this module may import only the standard library,
    httpx and its siblings (contract rule 5). What it returns is read by its two
    fields, `notes` and `partial`, for the same reason.
    """
    if error is not None:
        return ("not evaluated: the adapter itself raised, so the poll is an error "
                "before the guard is reached"), False, False, ()
    try:
        # No history: the guard says which rules that leaves unevaluated, rather
        # than judging them against an empty one.
        verdict = guard(items, set(known or ()))
        notes, partial = tuple(verdict.notes), bool(verdict.partial)
        unevaluated = tuple(verdict.unevaluated)
    except AdapterError as exc:
        return f"would fail: {exc}", True, False, ()
    except Exception as exc:  # a fault in the guard ends this verdict, not the replay
        # Counted as a trip: nothing was proven about this source.
        return f"could not be evaluated: {type(exc).__name__}", True, False, ()
    if partial:
        return (f"would mark the poll partial: {'; '.join(notes)}", False, True,
                unevaluated)
    if notes:
        # A note the runner would add to a poll it records as it is.
        return f"passes, with a note: {'; '.join(notes)}", False, False, unevaluated
    return "passes", False, False, unevaluated


def replay_capture(document: dict, name: str, today: str | None = None,
                   guard=None) -> ReplayOutcome:
    """Run the current adapter on one capture and compare. No network, no database:
    the adapter's only transport is the recording.

    `guard`, when given, is called as the runner calls it, `guard(items, known_keys)`,
    on the REPLAYED items and the capture's known keys."""
    outcome = _replay_capture(document, name, today)
    if guard is None:
        return outcome
    if outcome.status == "not replayable":
        outcome.guard = "not evaluated: not replayable"
        return outcome
    items, error = outcome.replayed
    (outcome.guard, outcome.guard_trips, outcome.guard_marks,
     outcome.guard_unevaluated) = _guard_verdict(
        guard, items, error, document.get("known_keys"))
    return outcome


def _replay_capture(document: dict, name: str, today: str | None) -> ReplayOutcome:
    from . import ADAPTERS  # the registry itself, read at call time

    source = document["source"]
    platform = source.get("platform")
    adapter_cls = ADAPTERS.get(platform)
    if adapter_cls is None:
        return ReplayOutcome(name, "not replayable",
                             [f"this build has no adapter for '{platform}'"])
    adapter = adapter_cls()
    transport = ReplayTransport(document["exchanges"])
    adapter.transport = transport
    opened = document.get("open_keys")
    adapter.open_keys = set(opened) if opened is not None else None
    known = document.get("known_keys")
    items, error = None, None
    try:
        items = adapter.fetch(
            dict(source),
            known_keys=set(known) if known is not None else None,
            detail_budget=document.get("detail_budget"),
        )
    except NotReplayable as exc:
        return ReplayOutcome(name, "not replayable", [str(exc)])
    except Exception as exc:  # what the poll records as the source's error
        error = exc
    replayed = result_record(items, adapter, error)

    today = today or date.today().isoformat()
    skip: tuple[str, ...] = ()
    details: list[str] = []
    if today != document.get("captured_on"):
        skip = RELATIVE_DATE_FIELDS.get(platform, ())
    lines = compare(document["result"], replayed, skip)
    left = transport.unconsumed()
    if left:
        shown = ", ".join(f"{m} {u}" for m, u in left[:FIRST_KEYS])
        more = f" and {len(left) - FIRST_KEYS} more" if len(left) > FIRST_KEYS else ""
        lines.append(f"{len(left)} recorded request(s) not asked: {shown}{more}")
    if skip:
        details.append(f"{', '.join(skip)}: not comparable: relative date (captured "
                       f"{document.get('captured_on')}, replayed {today})")
    if lines:
        outcome = ReplayOutcome(name, "differs", lines + details)
    elif skip:
        # Not "identical": two fields were not compared, and identical means exact.
        outcome = ReplayOutcome(name, "identical except fields not comparable", details)
    else:
        outcome = ReplayOutcome(name, "identical", [])
    outcome.replayed = (items, error)
    return outcome


def replay(directory: str | Path, today: str | None = None,
           guard=None) -> list[ReplayOutcome]:
    """Replay every capture in `directory`, with `time.sleep` stubbed throughout.
    `guard`: see `replay_capture`."""
    paths = sorted(Path(directory).glob(f"*{CAPTURE_SUFFIX}"))
    outcomes: list[ReplayOutcome] = []
    real_sleep = time.sleep
    time.sleep = lambda seconds: None
    try:
        for path in paths:
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
                source = document["source"]
                name = (f"{source.get('employer_name', '?')} ({source.get('platform')}, "
                        f"source {source.get('id')}) [{path.name}]")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                unreadable = ReplayOutcome(path.name, "not replayable",
                                           [f"unreadable capture: {exc}"])
                if guard is not None:
                    unreadable.guard = "not evaluated: not replayable"
                outcomes.append(unreadable)
                continue
            outcomes.append(replay_capture(document, name, today, guard))
    finally:
        time.sleep = real_sleep
    return outcomes


__all__ = ["CAPTURE_SUFFIX", "NotReplayable", "RecordingTransport",
           "Recorder", "ReplayMiss", "ReplayOutcome", "ReplayTransport", "replay"]
