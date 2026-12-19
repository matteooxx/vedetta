"""Handing the digest to the host to deliver.

The server already has a working, authenticated mail configuration — it sends its own
alerts with it. Reusing that means the application needs **no credential of its own**:
nothing to create, nothing to rotate, nothing to leak.

But the application runs in a container and the host's mail is only reachable from the
host. So the two are split: the application writes the digest to an outbox, and the
host's runner script delivers it and reports back.

That split turns out to be better than sending directly, for a reason that has nothing
to do with containers. **An undelivered digest stays in the outbox.** A send that fails
is retried on the next run instead of being lost — and an unsent digest is the one
failure the reader cannot discover by reading the digest.

The file format is deliberately dull: first line the subject, blank line, then the
body. Anything can read it, including a person wondering what went out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

NAME = re.compile(r"^run-(\d+)\.txt$")


@dataclass
class Pending:
    run_id: int
    path: Path
    subject: str
    body: str


def directory(db_path: str | Path) -> Path:
    return Path(db_path).parent / "outbox"


def write(db_path: str | Path, run_id: int, subject: str, body: str) -> Path:
    out = directory(db_path)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"run-{run_id}.txt"
    # Written through a temporary file and renamed, so the runner can never read a
    # half-written digest and mail it.
    temp = path.with_suffix(".txt.tmp")
    temp.write_text(f"{subject}\n\n{body}", encoding="utf-8")
    temp.replace(path)
    return path


def pending(db_path: str | Path) -> list[Pending]:
    """Everything waiting to go out, oldest run first."""
    out = directory(db_path)
    if not out.exists():
        return []
    found: list[Pending] = []
    for path in sorted(out.glob("run-*.txt")):
        match = NAME.match(path.name)
        if not match:
            continue
        text = path.read_text(encoding="utf-8")
        subject, _, body = text.partition("\n\n")
        found.append(Pending(run_id=int(match.group(1)), path=path,
                             subject=subject.strip(), body=body))
    found.sort(key=lambda item: item.run_id)
    return found


def clear(path: str | Path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


# How long a digest may sit in the outbox before its being there is a fault rather
# than a normal wait.
#
# Queueing is not an error: the mail transport belongs to the host, so a run started
# from the web interface writes the digest and the next scheduled run delivers it. On the
# worst timing that is a wait of just under 24 hours. 26 leaves that a clear margin,
# so a digest still queued past it is one that a delivery attempt has already failed
# on - which is the thing worth waking somebody for.
#
# Deliberately not "queued at all": an alert that is usually nothing is an alert the
# reader learns to skip, and this project's cardinal sin is a failure nobody reads.
STALE_AFTER_HOURS = 26


def outbox_state(db_path) -> dict:
    """What is waiting to be mailed, and for how long.

    Reported by /health because an undelivered digest is the one failure the reader
    cannot discover by reading the digest - there is no digest to read. Nothing here
    writes or deletes: the runner owns the outbox.
    """
    try:
        waiting = pending(db_path)
    except OSError as exc:
        # Said rather than swallowed. An outbox that cannot be listed is itself a
        # reason to look, and returning "nothing queued" here would be a lie that
        # reads as health.
        return {"readable": False, "stale": True,
                "error": f"{type(exc).__name__}: {exc}"}

    now = datetime.now(timezone.utc)
    queued = []
    oldest = None
    for item in waiting:
        try:
            written = datetime.fromtimestamp(item.path.stat().st_mtime, timezone.utc)
            hours = round((now - written).total_seconds() / 3600.0, 1)
        except OSError:
            # The file was listed and is now unreadable, most likely delivered and
            # cleared between the two calls. Counted, not aged.
            hours = None
        queued.append({"run": item.run_id, "queued_hours": hours})
        if hours is not None and (oldest is None or hours > oldest):
            oldest = hours

    return {"readable": True, "queued": len(waiting), "oldest_queued_hours": oldest,
            "stale_after_hours": STALE_AFTER_HOURS,
            "stale": oldest is not None and oldest >= STALE_AFTER_HOURS,
            "runs": queued}
