"""The core of `vedetta api v1`: the read-only open, the envelope, the error codes.

The contract is `docs/agent-interface.md`; this module holds its sections 3, 4 and
8.1 and 8.3, and decides nothing the contract leaves open (its section 12).

**The read-only open.** `open_ro` is the only way the read path reaches the database:

- it never calls `db.connect`, which creates the directory and the file and migrates
  the schema. A missing database is `database_missing`, and neither the database nor
  its directory is created: the path is looked at with `stat` only, and SQLite is
  asked for `mode=ro`. On an existing WAL database, though, SQLite may create `-wal`
  and `-shm` beside it and leave them after closing (contract section 8; measured on
  macOS, SQLite 3.55: `-wal` 0 B, `-shm` 32 KiB). In a directory that cannot be
  written, with no `-shm` present, the answer is `database_unreadable` ("attempt to
  write a readonly database"); a measurement on the production mount, before
  the installation, is still to be made;
- the connection opens the file with `mode=ro` and sets `PRAGMA query_only`, so a
  write through it fails twice over;
- nothing here opens the database, its `-wal` or its `-shm` other than through SQLite.
  POSIX locks belong to the process: closing any plain descriptor on the file drops
  every SQLite lock the process holds on it (`vedetta/web/health.py`, its docstring).
  Even the check that the file is a database is SQLite's own, a query of
  `sqlite_master`, never a read of the header.

**What is not fixed here, on purpose.** The contract ties only some error codes to an
exit status or a `retry` value (its section 4). The others are open (section 12,
item 4), so `EXIT_FOR_CODE` and `RETRY_FOR_CODE` hold only the filled cells, and
`exit_status` and `ApiError.as_dict` raise `NotFixed` rather than guess. `seq`,
`caller`, `gate_version` and `image_id` are the gate's: inside the image the command
puts `null` in them (section 12, item 8, operator 2026-12-15), and `envelope` takes
every one of them from its caller, with no default for any.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

API_VERSION = 1

# Section 4, in its order. Closed: a code not here is refused.
ERROR_CODES = (
    "bad_request",
    "unknown_verb",
    "unsupported_version",
    "forbidden",
    "not_found",
    "database_missing",
    "database_unreadable",
    "run_in_progress",
    "lock_lost",
    "interface_down",
    "config_invalid",
    "config_conflict",
    "confirmation_required",
    "confirmation_expired",
    "precondition_changed",
    "deploy_incomplete",
    "busy",
    "cap_reached",
    "operation_failed",
    "internal",
)

RETRY_VALUES = ("never", "after_lock", "after_deploy", "later")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_BUSY = 3

# Only the cells section 4 fills. A code absent here has no exit status or `retry`
# value yet: section 12, item 4. `bad_request`, `unknown_verb`, `not_found` and
# `internal` were filled by the operator on 2026-12-15, and so was the `retry` of
# `unsupported_version`.
EXIT_FOR_CODE = {
    "bad_request": EXIT_REFUSED,
    "unknown_verb": EXIT_REFUSED,
    "unsupported_version": EXIT_REFUSED,
    "not_found": EXIT_FAILED,
    "database_missing": EXIT_FAILED,
    "database_unreadable": EXIT_FAILED,
    "run_in_progress": EXIT_BUSY,
    "busy": EXIT_BUSY,
    "internal": EXIT_FAILED,
}
RETRY_FOR_CODE = {
    "bad_request": "never",
    "unknown_verb": "never",
    "unsupported_version": "never",
    "not_found": "never",
    "database_missing": "never",
    "database_unreadable": "never",
    "run_in_progress": "after_lock",
    "internal": "never",
}

# Section 3, in its order.
ENVELOPE_KEYS = (
    "api", "verb", "caller", "target", "ok", "data", "error", "contract",
    "truncated", "seq", "elapsed_ms", "at", "gate_version", "image_id",
)


class NotFixed(LookupError):
    """The contract has not fixed this yet (docs/agent-interface.md, section 12)."""


class ApiError(Exception):
    """A failure with one of the contract's error codes.

    Its `retry` is the contract's value for the code and cannot be given here, so no
    caller chooses one the contract has not fixed: for such a code it is `None`, and
    `as_dict` refuses."""

    def __init__(self, code: str, message: str, detail=None):
        if code not in ERROR_CODES:
            raise ValueError(f"{code!r} is not an error code of the contract")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.detail = detail
        self.retry = RETRY_FOR_CODE.get(code)

    def as_dict(self) -> dict:
        """The envelope's `error`: `{code, message, detail, retry}`."""
        if self.retry is None:
            raise NotFixed(f"no retry value is fixed for {self.code!r} "
                           f"(docs/agent-interface.md, section 12, item 4)")
        return {"code": self.code, "message": self.message, "detail": self.detail,
                "retry": self.retry}


def exit_status(code: str | None) -> int:
    """The exit status of an answer: 0 when it has no error code, else the code's own.

    Raises `NotFixed` for a code the contract ties to no exit status yet."""
    if code is None:
        return EXIT_OK
    if code not in ERROR_CODES:
        raise ValueError(f"{code!r} is not an error code of the contract")
    try:
        return EXIT_FOR_CODE[code]
    except KeyError:
        raise NotFixed(f"no exit status is fixed for {code!r} "
                       f"(docs/agent-interface.md, section 12, item 4)") from None


def envelope(*, verb: str, caller, target: dict, seq, elapsed_ms, at, gate_version,
             image_id, data=None, error: ApiError | None = None,
             truncated: bool = False) -> dict:
    """One answer, with exactly the keys of section 3, in its order.

    `ok` is `true` exactly when there is no error. `api` and `contract` are the
    contract's own values. Every field the gate may own is the caller's to give."""
    if error is not None and not isinstance(error, ApiError):
        raise TypeError("error must be an ApiError or None")
    answer = {
        "api": API_VERSION,
        "verb": verb,
        "caller": caller,
        "target": target,
        "ok": error is None,
        "data": data,
        "error": None if error is None else error.as_dict(),
        "contract": True,
        "truncated": bool(truncated),
        "seq": seq,
        "elapsed_ms": elapsed_ms,
        "at": at,
        "gate_version": gate_version,
        "image_id": image_id,
    }
    return answer


def _uri(path: Path) -> str:
    """A `mode=ro` URI for SQLite. `as_uri` escapes `?`, `#` and `%` in the path,
    which a bare `file:{path}` would read as the URI's own query or fragment.
    `absolute()` and not `os.path.abspath`, which folds `..` by the text of the path
    and so, after a symbolic link, names a file other than the one the system opens."""
    return Path(path).absolute().as_uri() + "?mode=ro"


def _missing(path: Path) -> bool:
    """Whether the file is absent, read with `stat` alone: never an open."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False        # present but not reachable: SQLite will say unreadable
    return False


def open_ro(path: str | Path) -> sqlite3.Connection:
    """The database at `path`, read-only. Never creates the database or its directory
    and never migrates; on a WAL database SQLite may leave `-wal` and `-shm` beside it
    (module docstring).

    Raises `ApiError` with `database_missing` when the file does not exist, and
    `database_unreadable` when SQLite cannot open it or it is not a database (SQLite
    reads the header on the first query, which is made here, so the failure comes
    from this call and not from the first read verb)."""
    path = Path(path)
    if _missing(path):
        raise ApiError("database_missing", "the database file does not exist")
    try:
        conn = sqlite3.connect(_uri(path), uri=True)
    except sqlite3.Error as exc:
        if _missing(path):           # removed between the stat and the open
            raise ApiError("database_missing",
                           "the database file does not exist") from None
        raise ApiError("database_unreadable", "the database cannot be opened",
                       detail=f"{type(exc).__name__}: {exc}") from None
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as exc:
        conn.close()
        raise ApiError("database_unreadable", "the file is not a readable database",
                       detail=f"{type(exc).__name__}: {exc}") from None
    conn.row_factory = sqlite3.Row
    return conn
