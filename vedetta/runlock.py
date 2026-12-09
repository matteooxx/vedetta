"""A lock so two runs cannot interleave.

The scheduled container and the interface's "run now" button write the same SQLite
database. SQLite in WAL mode tolerates concurrent readers and one writer, but two
runs polling the same sources would still produce doubled sightings and a confused
digest.

Implemented as a lock file holding the owner, a random token and two timestamps,
with a stale timeout - rather than an in-process mutex, because the two contenders are
different processes in different containers sharing one data volume. A process id
means nothing across containers, so the holder is known by its token; the clocks are
the host's, shared by both.

**Stale by the last sign of life, not by the start.** The holder refreshes the file
as it works (`tick`, throttled to once every `REFRESH_EVERY`), and a lock is taken
over only when it has not been refreshed for `STALE_AFTER`. A first reading of a large
board lasts over an hour; judged by its start, the lock was taken over half way
through it and two runs polled every source at once. The timeout itself stays: a
container killed mid-run must not block every future run, a silent outage of the
whole watch.

**Every write is whole.** A new lock is written to a temporary file and linked into
place (`os.link` fails if the lock exists); a refresh or a take-over writes a
temporary file and `os.replace`s it in. A reader never sees half a file. A take-over
is claimed first with a marker created exclusively and named after the exact bytes
judged stale, so of two contenders that judged one lock stale exactly one replaces it.

**A holder that lost the lock stops.** If the file no longer carries its token when it
refreshes - taken over after a real stall of `STALE_AFTER` - `tick` raises `LockLost`,
and raises again at every later call: two runs must not go on polling side by side.
Release removes the lock only if it is still ours.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

STALE_AFTER = timedelta(minutes=30)
# The holder rewrites the lock at most this often: once a minute against a stale
# window of thirty, so a run is taken over only after thirty missed refreshes.
REFRESH_EVERY = timedelta(seconds=60)
# Take-over markers older than this are swept away at every acquire: a claimant
# replaces the lock within moments of claiming, so a marker this old belongs to a
# contender that died, and kept it would block every later take-over of that lock. A
# FRESH marker of a dead claimant still costs up to this long of refused starts, then
# is cleared. Leftover temporary and released files of that age go the same way.
MARKER_KEPT = STALE_AFTER
# How many times acquire looks again when a take-over it attempted was claimed by
# another contender first.
ATTEMPTS = 3


def _now() -> datetime:
    """The clock every judgement here reads. Replaced in tests, never slept on."""
    return datetime.now(timezone.utc)


def _stamp(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


class RunInProgress(RuntimeError):
    def __init__(self, holder: dict):
        self.holder = holder
        refreshed = holder.get("refreshed_at")
        super().__init__(
            f"a run started by {holder.get('owner', 'unknown')} at "
            f"{holder.get('started_at', 'unknown')}"
            + (f", last refreshed at {refreshed}," if refreshed else "")
            + " is still in progress")


class LockLost(BaseException):
    """The run lock this process held now belongs to another run: this one stops.

    A BaseException, like SystemExit, on purpose: it is an order to stop, not a fault
    of the work in hand, and the runner's `except Exception` around a poll - which
    records any fault as the source's error and goes on to the next - must not turn it
    into one more failed poll and carry on polling beside the new holder."""

    def __init__(self, mine: dict, holder: dict | None):
        self.holder = holder or {}
        now_held = (f"it is now held by {self.holder.get('owner', 'unknown')}, started "
                    f"at {self.holder.get('started_at', 'unknown')}"
                    if holder else "the lock file is gone or unreadable")
        super().__init__(
            f"the run lock taken by {mine.get('owner', 'unknown')} at "
            f"{mine.get('started_at', 'unknown')} was lost - {now_held}, taken over "
            f"after {int(STALE_AFTER.total_seconds() // 60)} minutes without a "
            f"refresh - so this run stops here rather than poll alongside another")


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _last_sign(holder: dict) -> datetime | None:
    """When the holder last showed it was alive: its last refresh, or - for a lock
    written before refreshes existed, or not refreshed yet - its start."""
    for field in ("refreshed_at", "started_at"):
        raw = holder.get(field)
        if not raw:
            continue
        try:
            when = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return None
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return None


def _is_stale(holder: dict) -> bool:
    when = _last_sign(holder)
    return when is None or _now() - when > STALE_AFTER


def _temporary(path: Path, data: str) -> Path:
    """`data` written whole to a file of its own beside `path`."""
    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(data)
    return tmp


def _create(path: Path, data: str) -> bool:
    """Put `data` in place as the lock if there is none. False if there is one."""
    tmp = _temporary(path, data)
    try:
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def _replace(path: Path, data: str) -> None:
    tmp = _temporary(path, data)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _between_judging_and_claiming() -> None:
    """Nothing. A test puts a second contender here to interleave two take-overs."""


def _between_claiming_and_reading() -> None:
    """Nothing. A test puts a second contender here to interleave two take-overs."""


def _between_reading_and_replacing() -> None:
    """Nothing. A test puts a second contender here to interleave two take-overs."""

def _take_over(path: Path, judged: bytes, data: str) -> bool:
    """Replace the stale lock whose bytes were `judged`. True if this contender did.

    The claim is a marker named after those exact bytes, created exclusively: any
    other contender that judged the same file stale fails to create it and gives up,
    however late it arrives - which is why markers are kept, not removed. The file is
    read again after the claim, so a lock refreshed or replaced since the judgement is
    left alone."""
    _between_judging_and_claiming()
    digest = hashlib.sha256(judged).hexdigest()[:16]
    marker = path.parent / f".{path.name}.takeover-{digest}"
    try:
        os.close(os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return False
    _between_claiming_and_reading()
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        return _create(path, data)
    if current != judged:
        return False
    _between_reading_and_replacing()
    _replace(path, data)
    return True


def _sweep(path: Path) -> None:
    """Remove what a contender that died left beside the lock: take-over markers,
    temporary files, files moved aside for a release. Each by its age on the host's
    clock against the file's own - `_now` is the clock tests replace, a file's mtime
    is not - and only past `MARKER_KEPT`, which nothing alive keeps a file for."""
    prefix = f".{path.name}."
    for leftover in path.parent.glob(prefix + "*"):
        name = leftover.name
        if not (name.startswith(prefix + "takeover-") or name.endswith(".tmp")
                or name.endswith(".release")):
            continue
        try:
            age = time.time() - leftover.stat().st_mtime
            if age > MARKER_KEPT.total_seconds():
                leftover.unlink()
        except OSError:
            pass


class Held:
    """The lock as its holder sees it: refreshed by `tick`, released by `release`."""

    def __init__(self, path: Path, record: dict):
        self.path = path
        self.record = record
        self.refreshed = _now()
        self.lost: LockLost | None = None

    def tick(self) -> None:
        """A sign of life. Rewrites the lock at most once every `REFRESH_EVERY`;
        raises `LockLost` if it is no longer ours, and at every call after that."""
        if self.lost is not None:
            raise self.lost
        if _now() - self.refreshed >= REFRESH_EVERY:
            self.refresh()

    def refresh(self) -> None:
        current = _read(self.path)
        if current is None and not self.path.exists():
            # Gone - removed by hand, or by a release of the version before tokens.
            # Put back if nobody else has taken it meanwhile - but not by a holder
            # silent for the stale window: another run may have taken it over and
            # finished since, and this one would go on polling unnoticed.
            if _now() - self.refreshed > STALE_AFTER:
                self.lost = LockLost(self.record, None)
                raise self.lost
            if _create(self.path, json.dumps(self.record)):
                current = self.record
            else:
                current = _read(self.path)
        if current is None or current.get("token") != self.record["token"]:
            self.lost = LockLost(self.record, current)
            raise self.lost
        now = _now()
        self.record = dict(self.record, refreshed_at=_stamp(now))
        _replace(self.path, json.dumps(self.record))
        self.refreshed = now

    def release(self) -> None:
        """Remove the lock if it is still ours. It is moved aside first and read
        there, so another holder's lock is never deleted: if it is not ours it is put
        back, unless a newer one has appeared in its place meanwhile."""
        aside = self.path.parent / f".{self.path.name}.{self.record['token']}.release"
        current = _read(self.path)
        if current is None or current.get("token") != self.record["token"]:
            # Not ours - taken over: left where it is, never moved aside, so no
            # third run can start in the moment it would be away.
            return
        try:
            os.replace(self.path, aside)
        except FileNotFoundError:
            return
        held = _read(aside)
        if held is None or held.get("token") != self.record["token"]:
            try:
                os.link(aside, self.path)
            except FileExistsError:
                pass
        aside.unlink(missing_ok=True)


# The lock this process holds, for `tick`. One at a time: the lock excludes a second.
_held: Held | None = None
_guard = threading.Lock()


def tick() -> None:
    """A sign of life from wherever the work is: the lock this process holds, if any,
    is refreshed (throttled). Raises `LockLost` if it was taken over."""
    held = _held
    if held is not None:
        held.tick()


@contextmanager
def acquire(path: str | Path, owner: str = "unknown"):
    """Take the lock, or raise RunInProgress. Yields the `Held` lock.

    A lock not refreshed for the stale timeout is taken over: a container killed
    mid-run would otherwise block every future run, which would be a silent outage of
    the whole watch. The same holds one step later: a contender that died after
    claiming its take-over leaves a marker that refuses every later take-over of that
    lock, so markers are swept first, once older than `MARKER_KEPT` - a dead claimant
    costs up to thirty more minutes of refused starts, then nothing.
    """
    global _held
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = _now()
    record = {
        "owner": owner,
        "pid": os.getpid(),
        "token": secrets.token_hex(16),
        "started_at": _stamp(now),
        "refreshed_at": _stamp(now),
    }
    data = json.dumps(record)
    holder: dict = {}
    # First, so that a marker left by a contender that died after claiming its
    # take-over cannot refuse every later start: past the stale window it is gone.
    _sweep(path)
    for _ in range(ATTEMPTS):
        if _create(path, data):
            break
        try:
            judged = path.read_bytes()
        except FileNotFoundError:
            continue
        try:
            holder = json.loads(judged.decode("utf-8"))
            if not isinstance(holder, dict):
                holder = {}
        except Exception:
            holder = {}
        if not _is_stale(holder):
            raise RunInProgress(holder)
        if _take_over(path, judged, data):
            break
    else:
        raise RunInProgress(_read(path) or holder)
    held = Held(path, record)
    with _guard:
        _held = held
    try:
        yield held
    finally:
        with _guard:
            if _held is held:
                _held = None
        held.release()
