"""The read verbs of `vedetta api v1` answered inside the image
(docs/agent-interface.md, section 6; ADR-0021). First half: `runs`, `run`,
`sources`, `source`, `postings`, `posting`. Second half: `outbox`, `outbox-show`,
`digest-preview`, `config`, `config-check`, `dedupe-report`, `backfill-report`,
`check` (their own section, further down, says what each is built on).

Each function takes the database's path, and the configuration directory where it
reads the configuration, and returns the `data` of the contract's envelope; the
envelope itself is built by the caller (`core.envelope`). The keys of each `data`
are recorded in the contract's section 6, and `tests/api_golden/` holds them: a
removed or renamed key, or a changed type, fails a test.

**Read-only, and only through `core.open_ro`.** Every function that reads the
database opens it once, with `core.open_ro`, and closes it before returning;
`outbox`, `outbox_show` and `config` do not open it (the first two look at its file
with `stat` alone, `_require_database`), and `config_check` opens it only for the
files whose prediction reads it. Nothing here calls `db.connect` or opens a
database file otherwise. The existing functions reused here
take that read-only connection and only read: `progress.snapshot`, `run.silent_sources`,
`run.unwatched`, `db.source_dict`, `triage.history`, `digest.status.classify`,
`digest.status.seeded_count`, and the selection clauses of `facets`.
`digest.status.queued_runs` reads the outbox directory's files, never the database.

**`raw` is never answered.** A posting is read with an explicit column list, never
`p.*`, so the adapter's payload is not even fetched: `facets.page` selects `p.*`, which
is why `postings` builds its own query from the same selection clauses and adds the
cursor that `facets.page` lacks. Two reused functions of the second half do fetch it
and answer none of it: `rebuild.report_for` selects `p.*` and keeps named fields, and
`backfill.backfill` reads `raw` to count what it could rebuild.

**Not found and a bad argument.** A run, source or posting id that does not exist
raises `ApiError("not_found")`; an argument outside what a verb accepts raises
`ApiError("bad_request")`. Their exit status and `retry` are the contract's (its
section 4), held by `core`, never chosen here.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

from .. import backfill as backfill_mod
from .. import config as config_mod
from .. import configstore
from .. import db as db_mod
from .. import dedupe as dedupe_mod
from .. import facets
from .. import noroute
from .. import predict as predict_mod
from .. import progress
from .. import run as run_mod
from .. import triage as triage_mod
from ..adapters import ADAPTERS  # the registry object itself, never a copy
from ..digest import dispatch as dispatch_mod
from ..digest import outbox as outbox_mod
from ..digest import rebuild as rebuild_mod
from ..digest import status as digest_status
from ..profile import Profile
from . import core

# `--limit` of `runs` and `postings`, and `--polls` of `source`: the default when the
# argument is absent, and the largest accepted. 200 is the page `facets.page` gives
# the web interface by default.
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

# A poll's outcomes (`db.py`, table `source_poll`). `polls` in `runs` always carries
# these four, zero included; an outcome outside them is added beside them.
OUTCOMES = ("ok", "partial", "empty", "error")

# The selection fields of `postings`: the web interface's (`facets.Selection`).
SELECTION_FIELDS = tuple(f.name for f in dataclasses.fields(facets.Selection))
_LIST_FIELDS = tuple(f.name for f in dataclasses.fields(facets.Selection)
                     if f.default_factory is list)
_CLOSED_VALUES = {
    "scope": ("workable", "excluded", "all"),
    "state": ("open", "closed", "all"),
    "mode": tuple(facets.MODE_LABELS),
    "age": tuple(facets.AGE_DAYS),
    "triage": tuple(s.key for s in triage_mod.STAGES) + ("none",),
}

# A posting's own columns that are answered. An allowlist, so a column added to
# `posting` later is not answered until it is added here, and `raw` (the adapter's
# payload) never is. `title_norm` and `location_norm` are the reconciliation keys.
POSTING_COLUMNS = (
    "id", "employer_id", "title", "location", "url", "published_at",
    "first_seen_run", "last_seen_run", "closed_run", "is_pipeline", "dup_of",
    "workable", "blocked_by", "is_remote", "is_hybrid",
)
_POSTING_FLAGS = ("workable", "is_remote", "is_hybrid", "is_pipeline", "unseen",
                  "no_route")

# A source's own columns that are answered; `params` is answered parsed, as `params`.
SOURCE_COLUMNS = (
    "id", "employer_id", "platform", "identifier", "endpoint", "job_url_pattern",
    "job_url_exclude", "discovered_by", "evidence", "verified_on", "verified_note",
    "enabled", "health",
)

_POLL_COLUMNS = ("run_id", "outcome", "http_status", "item_count", "duration_ms",
                 "error", "note")

# The `digest` of `runs`: a stable identifier for each state of `digest.status`
# (operator, 2026-12-15). The values of `digest.status` are the labels
# `vedetta digest --list` prints, and stay as they are: this maps them, it does not
# replace them. A state missing here fails loudly (KeyError) rather than leak a label.
DIGEST_STATES = {
    digest_status.SENT: "sent",
    digest_status.QUEUED: "queued",
    digest_status.SEEDED: "seeded",
    digest_status.NEVER_REPORTED: "never_reported",
    digest_status.NOTHING_TO_REPORT: "nothing_to_report",
}


# --------------------------------------------------------------------- arguments

def _bad(message: str) -> core.ApiError:
    return core.ApiError("bad_request", message)


def _limit(value, name: str = "limit") -> int:
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(f"--{name} must be an integer")
    if not 1 <= value <= MAX_LIMIT:
        raise _bad(f"--{name} must be between 1 and {MAX_LIMIT}")
    return value


def _id(value, name: str):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _bad(f"{name} must be a positive integer")
    return value


def _required_id(value, name: str) -> int:
    if value is None:
        raise _bad(f"{name} is required")
    return _id(value, name)


def _flag(value):
    return None if value is None else bool(value)


def _open(db_path):
    return core.open_ro(Path(db_path))


# -------------------------------------------------------------------------- runs

def runs(db_path, *, limit=None, before=None) -> dict:
    """The runs, newest first, `limit` at a time; `before` is the cursor (an id).

    `state` is `progress.snapshot`'s, so a run with no sign of life for 10 minutes
    reads `interrupted` (`progress.STALE_AFTER`). `digest` is the state of
    `digest.status.classify` for a finished run, as its identifier in `DIGEST_STATES`,
    and null for any other: the classification is of finished runs
    (`vedetta digest --list`)."""
    limit = _limit(limit)
    before = _id(before, "--before")
    conn = _open(db_path)
    try:
        where, params = ("WHERE id < ?", [before]) if before is not None else ("", [])
        rows = conn.execute(
            f"SELECT id, seeding, digest_sent FROM run {where} "
            f"ORDER BY id DESC LIMIT ?", params + [limit + 1]).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        ids = [r["id"] for r in rows]
        counts = {}
        if ids:
            marks = ",".join("?" * len(ids))
            # The counts of `digest.status.finished_runs`, for this page only: that
            # function reads every finished run.
            counts = {r["run_id"]: r for r in conn.execute(
                "SELECT first_seen_run AS run_id, COUNT(*) AS first_seen, "
                "       SUM(CASE WHEN workable = 1 THEN 1 ELSE 0 END) AS workable "
                f"FROM posting WHERE first_seen_run IN ({marks}) "
                "GROUP BY first_seen_run", ids).fetchall()}
        queued = digest_status.queued_runs(db_path) if rows else set()
        answered = []
        for row in rows:
            snap = progress.snapshot(conn, row["id"])
            count = counts.get(row["id"])
            first_seen = count["first_seen"] if count else 0
            workable = (count["workable"] or 0) if count else 0
            digest = None
            if snap.state == "finished":
                digest = DIGEST_STATES[digest_status.classify(
                    {"id": row["id"], "digest_sent": row["digest_sent"],
                     "seeding": row["seeding"], "first_seen": first_seen,
                     "seeded": digest_status.seeded_count(
                         conn, row["id"], row["seeding"], first_seen)}, queued)]
            polls = {outcome: 0 for outcome in OUTCOMES}
            polls.update(snap.outcomes)
            answered.append({
                "id": row["id"],
                "started_at": snap.started_at,
                "finished_at": snap.finished_at,
                "state": snap.state,
                "trigger": snap.trigger,
                "seeding": bool(row["seeding"]),
                "error": snap.error,
                "digest": digest,
                "polls": polls,
                "first_seen": first_seen,
                "workable": workable,
            })
    finally:
        conn.close()
    return {"runs": answered,
            "next_before": answered[-1]["id"] if more else None}


def run(db_path, run_id) -> dict:
    """One run: its `progress.snapshot`, and every poll it made, in order."""
    run_id = _required_id(run_id, "ID")
    conn = _open(db_path)
    try:
        snap = progress.snapshot(conn, run_id)
        if snap is None:
            raise core.ApiError("not_found", f"no run {run_id}")
        polls = [dict(r) for r in conn.execute(
            "SELECT sp.source_id, e.display_name AS employer, s.platform, sp.outcome, "
            "       sp.http_status, sp.item_count, sp.duration_ms, sp.error, sp.note "
            "FROM source_poll sp JOIN source s ON s.id = sp.source_id "
            "JOIN employer e ON e.id = s.employer_id "
            "WHERE sp.run_id = ? ORDER BY sp.id", (run_id,)).fetchall()]
    finally:
        conn.close()
    return {"snapshot": dataclasses.asdict(snap), "polls": polls}


# ----------------------------------------------------------------------- sources

def _source_rows(conn, source_id=None) -> list:
    columns = ", ".join(f"s.{c}" for c in SOURCE_COLUMNS)
    where, params = ("WHERE s.id = ?", [source_id]) if source_id is not None else ("", [])
    return conn.execute(
        f"SELECT {columns}, s.params, e.display_name AS employer, "
        f"       e.key AS employer_key, e.enabled AS employer_enabled "
        f"FROM source s JOIN employer e ON e.id = s.employer_id {where} "
        f"ORDER BY s.id", params).fetchall()


def _sources(conn, rows) -> list[dict]:
    """Each source row as `sources` answers it."""
    # Every source a run polls, with its silent stretch: `run.silent_sources` with a
    # threshold of 0 lists each of them, however short the stretch.
    stretch = {s["source_id"]: s for s in run_mod.silent_sources(conn, threshold=0)}
    answered = []
    for row in rows:
        # `db.source_dict` reads the stored parameters back, and refuses one that
        # collides with a column of `source`. Given only those columns, so that
        # what it spreads beyond them is exactly the parameters.
        spread = db_mod.source_dict({c: row[c] for c in SOURCE_COLUMNS + ("params",)})
        params = {k: v for k, v in spread.items() if k not in SOURCE_COLUMNS}
        last = conn.execute(
            f"SELECT {', '.join(_POLL_COLUMNS)} FROM source_poll WHERE source_id = ? "
            f"ORDER BY run_id DESC LIMIT 1", (row["id"],)).fetchone()
        silence = stretch.get(row["id"])
        answered.append({
            "id": row["id"],
            "employer": row["employer"],
            "employer_key": row["employer_key"],
            "employer_enabled": bool(row["employer_enabled"]),
            "platform": row["platform"],
            "identifier": row["identifier"],
            "endpoint": row["endpoint"],
            "job_url_pattern": row["job_url_pattern"],
            "job_url_exclude": row["job_url_exclude"],
            "discovered_by": row["discovered_by"],
            "evidence": row["evidence"],
            "verified_on": row["verified_on"],
            "verified_note": row["verified_note"],
            "enabled": bool(row["enabled"]),
            "health": row["health"],
            "params": params,
            "has_adapter": row["platform"] in ADAPTERS,
            # Polled by every run: enabled, its employer enabled, and verified
            # (`run.verified_sources`).
            "polled": silence is not None,
            "last_poll": dict(last) if last is not None else None,
            "silence": None if silence is None else {
                "runs": silence["runs"],
                "last_ok_run": silence["last_ok_run"],
                "error": silence["error"],
                "note": silence["note"],
                "silent": silence["runs"] >= run_mod.SILENT_AFTER,
            },
        })
    return answered


def sources(db_path) -> dict:
    """Every source, by id, the employers no source watches (`run.unwatched`), and
    the no-route rule's account of them (`noroute.status`, ADR-0022)."""
    conn = _open(db_path)
    try:
        answered = _sources(conn, _source_rows(conn))
        unwatched = run_mod.unwatched(conn)
        no_route = noroute.status(conn)
    finally:
        conn.close()
    return {"sources": answered, "unwatched": unwatched, "no_route": no_route,
            "silent_after": run_mod.SILENT_AFTER}


def source(db_path, source_id, *, polls=None) -> dict:
    """One source as `sources` answers it, and its last `polls` polls, newest first."""
    source_id = _required_id(source_id, "ID")
    limit = _limit(polls, "polls")
    conn = _open(db_path)
    try:
        rows = _source_rows(conn, source_id)
        if not rows:
            raise core.ApiError("not_found", f"no source {source_id}")
        (answered,) = _sources(conn, rows)
        history = [dict(r) for r in conn.execute(
            f"SELECT {', '.join(_POLL_COLUMNS)} FROM source_poll WHERE source_id = ? "
            f"ORDER BY run_id DESC LIMIT ?", (source_id, limit)).fetchall()]
    finally:
        conn.close()
    return {"source": answered, "polls": history}


# ---------------------------------------------------------------------- postings

def _selection(given) -> facets.Selection:
    """A `facets.Selection` from the caller's fields, refused rather than guessed:
    `facets` reads an unknown `scope` as no filter at all, which would answer every
    posting to a typo."""
    given = dict(given or {})
    unknown = sorted(set(given) - set(SELECTION_FIELDS))
    if unknown:
        raise _bad(f"unknown selection field(s): {', '.join(unknown)}")
    fields = {}
    for name, value in given.items():
        if name in _LIST_FIELDS:
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, (list, tuple)) or not all(
                    isinstance(v, str) for v in value):
                raise _bad(f"selection field {name} takes text values")
            value = [v for v in value if v]
        elif name == "unseen":
            if not isinstance(value, bool):
                raise _bad("selection field unseen is true or false")
        elif name == "first_run":
            # A JSON integer, or the digits the command line passes. A boolean is an
            # int in Python and is refused explicitly.
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                number = value if value < 10 ** 18 else None
            else:
                number = facets.run_number(value)
            if number is None:
                raise _bad("selection field first_run is a run number, "
                           "digits only (0 or more)")
            value = number
        else:
            if not isinstance(value, str):
                raise _bad(f"selection field {name} takes one text value")
            value = value.strip() if name == "q" else value
        allowed = _CLOSED_VALUES.get(name)
        if allowed is not None:
            values = value if isinstance(value, list) else [value]
            wrong = [v for v in values if v not in allowed]
            if wrong:
                raise _bad(f"selection field {name}: {', '.join(wrong)} not one of "
                           f"{', '.join(allowed)}")
        fields[name] = value
    return facets.Selection(**fields)


def _posting_rows(conn, where: list[str], params: list, limit: int) -> list[dict]:
    """Postings as `postings` answers them, newest first: the columns of
    `POSTING_COLUMNS` and what `facets.page` adds to each, and never `raw`."""
    flag, flag_params = facets.unseen_clause()
    columns = ", ".join(f"p.{c}" for c in POSTING_COLUMNS)
    sql = (f"SELECT {columns}, e.display_name AS employer, e.key AS employer_key, "
           f"(SELECT state FROM triage t WHERE t.posting_id = p.id) AS triage, "
           f"{facets._RUNS_UNSEEN} AS runs_unseen, {flag} AS unseen, "
           f"{noroute.ended_clause(conn, 'p')} AS no_route "
           f"FROM posting p JOIN employer e ON e.id = p.employer_id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY p.id DESC LIMIT ?")
    rows = [dict(r) for r in conn.execute(sql, flag_params + params + [limit]).fetchall()]
    for row in rows:
        for name in _POSTING_FLAGS:
            row[name] = _flag(row[name])
        row["labels"] = [dict(x) for x in conn.execute(
            """SELECT kind, severity, value, explain, produced_by, rule_id
               FROM label WHERE posting_id=? ORDER BY severity, rule_id""",
            (row["id"],)).fetchall()]
        row["places"] = [x[0] for x in conn.execute(
            "SELECT place FROM posting_place WHERE posting_id=? ORDER BY place",
            (row["id"],)).fetchall()]
        row["skills_have"] = [x[0] for x in conn.execute(
            "SELECT term FROM posting_skill WHERE posting_id=? AND have=1 ORDER BY term",
            (row["id"],)).fetchall()]
        row["skills_missing"] = [x[0] for x in conn.execute(
            "SELECT term FROM posting_skill WHERE posting_id=? AND have=0 ORDER BY term",
            (row["id"],)).fetchall()]
    return rows


def postings(db_path, *, selection=None, limit=None, before=None) -> dict:
    """The postings the web interface's selection picks, newest first, `limit` at a
    time; `before` is the cursor (an id). `total` counts the whole selection,
    whatever the cursor."""
    chosen = _selection(selection)
    limit = _limit(limit)
    before = _id(before, "--before")
    where, params = facets._clauses(chosen)
    if before is not None:
        where = where + ["p.id < ?"]
        params = params + [before]
    conn = _open(db_path)
    try:
        rows = _posting_rows(conn, where, params, limit + 1)
        total = facets.total(conn, chosen)
    finally:
        conn.close()
    more = len(rows) > limit
    rows = rows[:limit]
    return {"selection": {name: getattr(chosen, name) for name in SELECTION_FIELDS},
            "postings": rows, "total": total,
            "next_before": rows[-1]["id"] if more else None}


def posting(db_path, posting_id, *, text: bool = False) -> dict:
    """One posting as `postings` answers it, with its triage and the triage's events,
    its sightings, and where its stored text came from. `text`, the stored text
    itself, is in the answer only when asked for."""
    posting_id = _required_id(posting_id, "ID")
    if not isinstance(text, bool):
        raise _bad("--text is a flag")
    conn = _open(db_path)
    try:
        rows = _posting_rows(conn, ["p.id = ?"], [posting_id], 1)
        if not rows:
            raise core.ApiError("not_found", f"no posting {posting_id}")
        current = conn.execute(
            "SELECT state, note, decided_at FROM triage WHERE posting_id = ?",
            (posting_id,)).fetchone()
        events = triage_mod.history(conn, posting_id)
        sightings = [dict(r) for r in conn.execute(
            "SELECT g.run_id, g.source_id, s.platform, g.platform_key "
            "FROM sighting g JOIN source s ON s.id = g.source_id "
            "WHERE g.posting_id = ? ORDER BY g.run_id, g.id", (posting_id,)).fetchall()]
        stored = conn.execute(
            "SELECT origin, stored_at, length(text) AS length, text "
            "FROM posting_text WHERE posting_id = ?", (posting_id,)).fetchone()
    finally:
        conn.close()
    answer = {
        "posting": rows[0],
        "triage": dict(current) if current is not None else None,
        "triage_events": events,
        "sightings": sightings,
        "text_origin": None if stored is None else {
            "origin": stored["origin"], "stored_at": stored["stored_at"],
            "length": stored["length"]},
    }
    if text:
        answer["text"] = stored["text"] if stored is not None else None
    return answer


# ===================================================================== second half
#
# `outbox`, `outbox-show`, `digest-preview`, `config`, `config-check`,
# `dedupe-report`, `backfill-report`, `check`. Each reuses the function the command
# line or the web interface already answers with, and none of them writes the
# database, the configuration directory, the outbox or anything else, or reaches
# the network:
#
# - `outbox.outbox_state` and `outbox.pending` list and read the outbox's files.
#   They never open the database, so `outbox` and `outbox-show` do not either; they
#   only look at its file with `stat` first (`_require_database`).
# - `rebuild.report_for` only selects; `dispatch.compose` only renders. What
#   `vedetta digest --run N` does after them, `dispatch.dispatch`, is the part that
#   queues, sends and marks a digest sent, and it is not called here.
# - `configstore.read` reads one file of the four in `CONFIG_NAMES` below.
# - `configstore.validate` parses and checks the candidate text, and `predict` reads
#   the open postings: together the body of the web interface's Check
#   (`_check_config`, inside `web.app.create_app`), which is a closure opening the
#   database with `db.connect`, so it is reproduced here with `core.open_ro` rather
#   than called. `configstore.save` is never called.
# - `dedupe.find` only selects; `dedupe.apply` is what writes.
# - `backfill.backfill(conn, apply=False)` only selects. It calls `runlock.tick`,
#   which refreshes the run lock only in a process holding one, and nothing here
#   takes the lock.
# - `check` runs `db.check`'s two queries through `core.open_ro`. `db.check` itself
#   is not called: it answers a missing file and an empty one alike with a `reason`,
#   lets a file that is not a database raise, and does not set `query_only`. The
#   contract answers those `database_missing`, `ok: false, objects: 0` and
#   `database_unreadable`, which is what `core.open_ro` gives. Both open the same URI,
#   `db.ro_uri` (D35).

# The digest of a configuration file is `configstore`'s, the one the web interface
# shows and a later `config-save --expected` is checked against.
#
# The four files of the contract (section 6 of docs/agent-interface.md), written out
# rather than read from `configstore.EDITABLE`. That list also carries `review`, the
# optional AI review's file, which the agent interface never exposes, enabled or not
# (docs/agent-interface.md, section 6): `config review` and `config-check review` are
# `bad_request`, as any name outside these four, and the refusal names these four.
CONFIG_NAMES = ("profile", "watchlist", "rules", "settings")


def _config_name(name) -> str:
    if not isinstance(name, str) or name not in CONFIG_NAMES:
        raise _bad(f"NAME must be one of {', '.join(CONFIG_NAMES)}")
    return name


def _load_config(config_dir):
    """The configuration as the command line loads it (`config.load`), from
    `config_dir`. Its own `database` setting is not used: the database is the one
    the caller names, so the root given here places nothing."""
    config_dir = Path(config_dir)
    return config_mod.load(config_dir.parent, str(config_dir))


# ------------------------------------------------------------------------ outbox

def _require_database(db_path) -> None:
    """`database_missing` when the database file does not exist, looked at with
    `stat` alone (`core._missing`, the check `core.open_ro` makes first): nothing is
    opened or created. The outbox lives beside the database, so a runtime directory
    that is missing or mapped to the wrong place would otherwise read as a healthy,
    empty outbox (orchestrator's choice, 2026-12-15)."""
    if core._missing(Path(db_path)):
        raise core.ApiError("database_missing", "the database file does not exist")


def outbox(db_path) -> dict:
    """The queued digests and their ages: `outbox.outbox_state`, the figures the
    web interface's /health reports, with every key present whether or not the
    outbox could be listed. The database is not opened, only looked at with `stat`:
    a missing one is `database_missing`."""
    _require_database(db_path)
    state = outbox_mod.outbox_state(db_path)
    readable = bool(state["readable"])
    return {
        "readable": readable,
        "error": None if readable else state.get("error"),
        "queued": state.get("queued") if readable else None,
        "oldest_queued_hours": state.get("oldest_queued_hours"),
        "stale_after_hours": outbox_mod.STALE_AFTER_HOURS,
        "stale": bool(state["stale"]),
        "runs": state.get("runs") if readable else None,
    }


def outbox_show(db_path, run_id) -> dict:
    """One queued digest, as `vedetta outbox --show RUN` prints it: its subject and
    body. A run with nothing queued, existing or not, is `not_found`. The database
    is not opened, only looked at with `stat`: a missing one is `database_missing`."""
    run_id = _required_id(run_id, "RUN")
    _require_database(db_path)
    for item in outbox_mod.pending(db_path):
        if item.run_id == run_id:
            return {"run_id": item.run_id, "subject": item.subject, "body": item.body}
    raise core.ApiError("not_found", f"no queued digest for run {run_id}")


def digest_preview(db_path, config_dir, run_id) -> dict:
    """The run's digest rebuilt, as `vedetta digest --run N --stdout` prints it:
    `subject`, a blank line, then `body`. Nothing is queued, sent or marked."""
    run_id = _required_id(run_id, "RUN")
    cfg = _load_config(config_dir)
    conn = _open(db_path)
    try:
        try:
            report = rebuild_mod.report_for(conn, cfg, run_id)
        except LookupError:
            raise core.ApiError("not_found", f"no run {run_id}") from None
    finally:
        conn.close()
    subject, body = dispatch_mod.compose(report, cfg)
    return {"run_id": run_id, "subject": subject, "body": body}


# ------------------------------------------------------------------------ config

def config(config_dir, name, *, example: bool = False) -> dict:
    """One configuration file: its text, its digest, and whether it is the shipped
    example (`configstore.read`). With `example`, the shipped example beside it,
    whether or not a live file exists. The database is not opened."""
    name = _config_name(name)
    if not isinstance(example, bool):
        raise _bad("--example is a flag")
    found = configstore.read(Path(config_dir), name, prefer_example=example)
    return {"name": found.name, "text": found.text, "digest": found.digest,
            "is_example": found.is_example}


def config_check(db_path, config_dir, name, text) -> dict:
    """Whether `text` would save as the file `name`, and what it would do to the
    open postings: the web interface's Check. Nothing is saved.

    `would_save` is `configstore.validate`'s verdict, which is the whole of what
    the save path refuses when no digest is given to compare against. `error` is
    its reason when it refuses, and `effect` is then null: the web interface
    predicts nothing for a text that would not save. Otherwise `effect` is
    `predict`'s, by file. The database is opened only when the prediction reads
    it, for `profile` and `rules`."""
    name = _config_name(name)
    if not isinstance(text, str):
        raise _bad("the candidate text must be text")
    try:
        candidate = configstore.validate(name, text)
    except configstore.ConfigError as exc:
        return {"name": name, "would_save": False, "error": str(exc), "effect": None}
    cfg = _load_config(config_dir)
    if name in ("profile", "rules"):
        conn = _open(db_path)
        try:
            if name == "profile":
                effect = predict_mod.profile_effect(conn, cfg.profile,
                                                    Profile.from_dict(candidate))
            else:
                effect = predict_mod.rules_effect(conn, cfg.rules, candidate)
        finally:
            conn.close()
    elif name == "settings":
        effect = predict_mod.settings_effect(cfg.settings, candidate)
    else:
        effect = {"kind": name}
    return {"name": name, "would_save": True, "error": None, "effect": effect}


# ------------------------------------------------------- what --apply would change

def dedupe_report(db_path) -> dict:
    """What `vedetta dedupe --apply` would change: every pair `dedupe.find` makes,
    and `closed_run`, the run each folded posting would be closed against (the
    latest run; null when there is none, and `--apply` then refuses)."""
    conn = _open(db_path)
    try:
        pairs = dedupe_mod.find(conn)
        latest = conn.execute("SELECT max(id) FROM run").fetchone()[0]
    finally:
        conn.close()
    return {"pairs": [dataclasses.asdict(pair) for pair in pairs],
            "closed_run": latest}


def backfill_report(db_path) -> dict:
    """What `vedetta backfill-text --apply` would change: `backfill.backfill`'s
    report, made with `apply=False`. `with_text` is the number of texts it would
    store."""
    conn = _open(db_path)
    try:
        report = backfill_mod.backfill(conn, apply=False)
    finally:
        conn.close()
    return dataclasses.asdict(report)


# ------------------------------------------------------------------------- check

def check(db_path) -> dict:
    """The database integrity check, run whole: `db.check`'s queries and answer,
    through `core.open_ro` (see above for why not `db.check` itself). Slow on a
    large database: `PRAGMA quick_check` reads every page."""
    conn = _open(db_path)
    try:
        objects = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    return {"ok": objects > 0 and quick == "ok", "objects": objects,
            "quick_check": quick}


__all__ = ["runs", "run", "sources", "source", "postings", "posting",
           "outbox", "outbox_show", "digest_preview", "config", "config_check",
           "dedupe_report", "backfill_report", "check",
           "DEFAULT_LIMIT", "MAX_LIMIT", "SELECTION_FIELDS", "DIGEST_STATES",
           "CONFIG_NAMES"]
