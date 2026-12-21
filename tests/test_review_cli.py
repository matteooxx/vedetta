"""`vedetta ai-review`: seven forms, and the ones that must do nothing.

The command's whole value is a **negative**, so most of what is here is a measurement
of something not happening.

* **The daily run must not depend on the review at all.** Two tests measure it in a
  subprocess: one where `vedetta.review` is made unimportable, and one where
  `config/review.yaml` holds invalid YAML. The import test is run **with and without**
  the blocker, because the second half is what catches a top-level import that happens
  to work: the run completes, and `vedetta.review` is still not in `sys.modules`.
* **No model is ever called and no socket is ever opened.** `providers.send` is
  monkeypatched everywhere a call could happen, and the read-only forms are measured
  with `socket.socket` replaced by something that raises **as well as** `send`,
  because either alone can be bypassed.
* **"Writes nothing" is counted, not asserted.** `Wired.witness` is the row counts of
  the three review tables **and** the size and modification time of every file the
  database is made of.

  Two things about that witness were measured rather than assumed, and both would make
  a weaker version of it vacuous:

  1. **The main `.db` file alone proves nothing.** The database runs in WAL mode
     (`db.SCHEMA`), so a committed row lands in `vedetta.db-wal` and leaves
     `vedetta.db` byte-for-byte and timestamp-for-timestamp identical. Measured here:
     after `--queue 1 --apply` wrote a row, `vedetta.db` was 4,096 bytes with an
     unchanged mtime, while `-wal` grew from 469,712 to 477,952. "The database
     file's mtime and size" is therefore **not a witness** on its own; the `-wal`
     file and the row counts are.
  2. **The fixture keeps a connection open on purpose.** Closing the last connection
     to a WAL database checkpoints it, which rewrites the main file and truncates the
     `-wal` - so a read-only command would change the files on disk without writing a
     single row, and the witness would fail for the wrong reason.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from vedetta import cli as cli_mod
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta.review import providers, settings as settings_mod, store, worker

ROOT = Path(__file__).resolve().parent.parent

NOW = "2026-06-15T10:00:00+00:00"
ORIGIN = "first-sight"

# The three things a `--probe` may not carry. They are in the ordinary fixture rather
# than in one special test, so that every test of every form is also a test of where
# they do and do not appear: `--show` prints all three, the probe prints none.
BRIEF_SENTINEL = "SENTINEL-BRIEF-QZX1"
CRITERION_SENTINEL = "SENTINEL-CRITERION-QZX2"
ADVERT_SENTINEL = "SENTINEL-ADVERT-QZX3"
SENTINELS = (BRIEF_SENTINEL, CRITERION_SENTINEL, ADVERT_SENTINEL)

TEXT = (f"This is a fully remote role on the platform team. {ADVERT_SENTINEL}. We "
        f"welcome people early in their career.")

BROKEN_YAML = "enabled: true\nprovider: [unclosed\n  - and: wrong\n"


def review_doc(**over) -> dict:
    doc = {
        "enabled": True,
        "provider": {"dialect": "ollama", "url": "http://127.0.0.1:11434",
                     "model": "a-model", "hosted": False, "context_tokens": 8192,
                     "max_output_tokens": 900, "timeout_seconds": 600, "extra": {}},
        "limits": {"daily": 40, "max_advert_chars": 4000},
        "brief": f"Platform work, remote, no on-call. {BRIEF_SENTINEL}",
        "criteria": [{"id": "remote", "weight": 3,
                      "ask": f"Is the work remote? {CRITERION_SENTINEL}"}],
        "recommend_at": 60,
    }
    doc.update(over)
    return doc


def reply_text(reference) -> str:
    import json
    return json.dumps({"reference": reference, "marks": {
        "remote": {"mark": "met", "quote": "fully remote role", "why": "it says so"},
    }})


class Recorder:
    """A `providers.send` that records what it was given and answers it.

    It is the seam every form that could send goes through, so a test can both assert
    what was sent and assert that nothing was.
    """

    def __init__(self):
        self.calls = []

    def __call__(self, provider, request, *, ids=(), **rest):
        self.calls.append({"provider": provider, "request": request,
                           "ids": tuple(ids)})
        return providers.Answer(
            text=reply_text(request.reference), stopped="stop", cut_off=False,
            capped=False, status=200, seconds=0.5, model_reported="a-model:tag",
            prompt_tokens=101, output_tokens=42)


def exploding_send(*args, **kwargs):
    raise AssertionError("this form of ai-review may not call a model")


class Wired:
    """A root the CLI can be pointed at, with a database that already exists."""

    def __init__(self, root, config_dir, cfg, raw, conn):
        self.root = root
        self.config_dir = config_dir
        self.cfg = cfg
        self.raw = raw
        self.conn = conn
        self.db = Path(cfg.db_path)
        self.lock_path = self.db.parent / worker.LOCK_NAME

    # --- the configuration ---
    def review_yaml(self, doc=None, **over):
        path = Path(self.config_dir) / "review.yaml"
        path.write_text(yaml.safe_dump(review_doc(**over) if doc is None else doc),
                        encoding="utf-8")
        return settings_mod.load(self.config_dir)

    def break_review_yaml(self):
        path = Path(self.config_dir) / "review.yaml"
        path.write_text(BROKEN_YAML, encoding="utf-8")
        loaded = settings_mod.load(self.config_dir)
        # The control for every test that uses it: a file that happened to parse would
        # make those tests vacuous while leaving them green.
        assert loaded.problems, "the broken file must really be broken"
        return loaded

    # --- the run's side, through a plain connection ---
    def run_row(self, run_id, state="finished"):
        self.raw.execute(
            "INSERT INTO run (id, started_at, finished_at, trigger, state) "
            "VALUES (?,?,?,'cron',?)",
            (run_id, "2026-06-01T00:00:00+00:00",
             "2026-06-01T01:00:00+00:00" if state == "finished" else None, state))
        self.raw.commit()

    def posting(self, pid, *, first_seen_run=6, text=TEXT, workable=1):
        title = f"Engineer {pid}"
        self.raw.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, first_seen_run, last_seen_run, workable)
               VALUES (?,1,?,?,?,?,?,?,?)""",
            (pid, title, title.lower(), "Dublin, Ireland", "dublin, ireland",
             first_seen_run, first_seen_run, workable))
        self.raw.execute(
            "INSERT INTO posting_text (posting_id, text, origin, stored_at) "
            "VALUES (?,?,?,?)", (pid, text, ORIGIN, NOW))
        self.raw.commit()
        return pid

    def close_posting(self, pid, *, closed_run=43):
        """What a run does to a posting that is gone: closed, and not workable."""
        self.raw.execute(
            "UPDATE posting SET workable = 0, closed_run = ? WHERE id = ?",
            (closed_run, pid))
        self.raw.commit()

    def status(self):
        return worker.status(self.conn, loaded=settings_mod.load(self.config_dir),
                             lock_path=self.lock_path, now=worker._now)

    def lock(self, owner="cli:cron", started="2026-06-15T09:59:00+00:00"):
        import json
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.write_text(
            json.dumps({"owner": owner, "pid": 4242, "started_at": started}),
            encoding="utf-8")

    # --- what the command did, and what it did not ---
    def rows(self):
        return [dict(row) for row in
                self.conn.execute("SELECT * FROM ai_review ORDER BY id")]

    def counts(self) -> dict:
        return {table: self.conn.execute(
            f"SELECT count(*) FROM {table}").fetchone()[0] for table in store.TABLES}

    def files(self) -> dict:
        """Every file the database is made of, by size and modification time."""
        out = {}
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db) + suffix)
            out[suffix or "db"] = ((path.stat().st_size, path.stat().st_mtime_ns)
                                   if path.exists() else None)
        return out

    def witness(self) -> tuple:
        return self.counts(), self.files()

    # --- the command itself ---
    def ai(self, *form) -> int:
        return cli_mod.main(["--root", str(self.root), "--config-dir",
                             str(self.config_dir), "ai-review", *form])

    def run(self, *form) -> int:
        return cli_mod.main(["--root", str(self.root), "--config-dir",
                             str(self.config_dir), "run", *form])


@pytest.fixture(autouse=True)
def forget_open_rows():
    """`worker._OPENED` is process-wide state, so one test must not inherit another's."""
    worker._OPENED.clear()
    yield
    worker._OPENED.clear()


@pytest.fixture()
def wired(tmp_path, offline_config):
    """Six finished runs, one employer, the review enabled, the baseline armed at 6.

    The baseline at 6 is the latest stopped run, so **every** posting the tests make is
    standing: unreachable from `trigger="new"` for ever, and reachable only through
    `--queue`. That is the shape the standing-set test needs and the shape a real
    database has the moment the review is switched on.

    The two connections stay open for the whole test - see the module docstring on why
    closing the last one would spoil the witness.
    """
    cfg = config_mod.load(tmp_path, offline_config)
    raw = db_mod.connect(cfg.db_path)
    raw.execute("INSERT INTO employer (id, key, display_name) "
                "VALUES (1,'alpha','Alpha')")
    raw.commit()
    conn = store.connect(cfg.db_path)
    place = Wired(tmp_path, offline_config, cfg, raw, conn)
    for run_id in range(1, 7):
        place.run_row(run_id)
    place.review_yaml()
    store.state_set(conn, worker.BASELINE_KEY, 6, now=NOW)
    try:
        yield place
    finally:
        conn.close()
        raw.close()


# ---- the point of the whole command ---------------------------------------------

# The head of every driver script: it puts **this** repository on the path itself, so
# that nothing about how the interpreter is invoked can decide which copy of `vedetta`
# is measured. A test that measured the editable install instead is how this was
# learnt.
DRIVER_HEAD = """
import sys
sys.path.insert(0, {root!r})
import importlib.abc
import vedetta
print("VEDETTA", vedetta.__file__, flush=True)
"""

# `vedetta.review` made unimportable the way a missing dependency or a half-deployed
# image would make it, installed by the script itself and not by a `sitecustomize` the
# interpreter may ignore - see `_run_driver`.
DRIVER_BLOCK = """
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "vedetta.review" or name.startswith("vedetta.review."):
            raise ImportError("vedetta.review is deliberately unimportable")
        return None


sys.meta_path.insert(0, Block())
try:
    import vedetta.review
except ImportError:
    print("BLOCKER_IN_FORCE True", flush=True)
else:
    print("BLOCKER_IN_FORCE False", flush=True)
"""

DRIVER_RUN = """
from vedetta import cli
print("CLI_REVIEW %s" % ("vedetta.review" in sys.modules), flush=True)
code = cli.main(["--root", {root!r}, "--config-dir", {config_dir!r},
                 "run", "--stdout"])
print("RUN_EXIT %d" % code, flush=True)
print("RUN_REVIEW %s" % ("vedetta.review" in sys.modules), flush=True)
print("DONE", flush=True)
"""


def _run_driver(body, tmp_path, *, name="driver.py", timeout=90):
    """Run a generated script with `python -I`, and nothing it can ignore.

    **The shims are in the script, never on `PYTHONPATH`.** Isolated mode ignores
    `PYTHONPATH` for `sys.path` and loads no `sitecustomize`, so a blocker passed that
    way is never loaded: the subprocess then imports the editable install, nothing is
    blocked, and the test passes while measuring nothing. This file keeps `-I` only
    because the script carries everything itself, and adds `-B` because isolated
    mode also ignores `PYTHONDONTWRITEBYTECODE`: without it the child would leave
    `__pycache__` in the working tree.
    """
    script = tmp_path / name
    script.write_text(DRIVER_HEAD.format(root=str(ROOT)) + body, encoding="utf-8")
    env = dict(os.environ)
    env.pop("PYTHONSTARTUP", None)
    done = subprocess.run([sys.executable, "-I", "-B", str(script)], capture_output=True,
                          text=True, cwd=str(tmp_path), env=env, timeout=timeout)
    assert done.returncode == 0, (done.stdout, done.stderr)
    # The copy under test is this working tree, not whatever is installed.
    assert f"VEDETTA {ROOT / 'vedetta' / '__init__.py'}" in done.stdout, done.stdout
    return done


@pytest.mark.parametrize("review_breaks", [True, False])
def test_a_run_completes_with_the_review_unimportable_and_never_imports_it(
        wired, review_breaks):
    """The run completes, and the half that catches an import which happens to work.

    With the blocker, a top-level `import vedetta.review` in `cli.py` makes
    `from vedetta import cli` raise and the run never happens. **Without** it, the
    import would succeed - every machine that runs this suite has a working review
    package - and the only witness left is `vedetta.review` not being in
    `sys.modules` after a whole run. Both halves are asserted, because the mutation
    this test exists for is invisible to the second without the first and invisible to
    the first without the second.
    """
    body = (DRIVER_BLOCK if review_breaks else "") + DRIVER_RUN.format(
        root=str(wired.root), config_dir=str(wired.config_dir))
    done = _run_driver(body, wired.root)

    if review_breaks:
        assert "BLOCKER_IN_FORCE True" in done.stdout, done.stdout
    assert "CLI_REVIEW False" in done.stdout, \
        "importing vedetta.cli must not import the review package"
    assert "RUN_EXIT 0" in done.stdout, (done.stdout, done.stderr)
    assert "RUN_REVIEW False" in done.stdout, \
        "and a whole run must not import it either"
    assert "DONE" in done.stdout, "main() must return, not raise"
    assert "Traceback" not in done.stderr, done.stderr


def test_a_run_completes_with_an_invalid_review_yaml(wired, capsys):
    """`config.load` must not read `review.yaml`, and nothing on the run's path
    may either: a file the reader is half way through editing cannot be allowed to stop
    the watch.

    `break_review_yaml` asserts the file really is broken, which is this test's own
    control - a file that happened to parse would leave it green and vacuous.
    """
    wired.break_review_yaml()
    wired.posting(1)

    assert wired.run("--stdout") == 0
    out = capsys.readouterr().out
    assert "Vedetta - run" in out, out

    # And the report says what is wrong, which is the other half: the run ignores the
    # file, the review command explains it.
    assert wired.ai() == 1
    assert "is not valid YAML" in capsys.readouterr().out


# ---- the forms that must do nothing ---------------------------------------------

@pytest.mark.parametrize("form", [(), ("--show", "1"), ("--queue", "3")],
                         ids=["report", "show", "queue"])
def test_the_read_only_forms_write_nothing_and_open_no_socket(wired, monkeypatch,
                                                              capsys, form):
    """The report, `--show` and `--queue` without `--apply`, each in turn.

    *Opens no socket* is proved by making it impossible in two independent ways -
    `socket.socket` raises and `providers.send` fails the test - because either alone
    can be bypassed: a form that built its own HTTP client would get past the second,
    and a form that called `send` with a stubbed transport would get past the first.

    *Writes nothing* is proved by counting: the rows of all three review tables and
    the size and mtime of every file the database is made of (see the module
    docstring on why the main file alone is not a witness).
    """
    wired.posting(1)
    wired.posting(2)
    wired.posting(3)
    before = wired.witness()

    def no_socket(*args, **kwargs):
        raise AssertionError("no form of this command may open a socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(providers, "send", exploding_send)

    assert wired.ai(*form) == 0
    out = capsys.readouterr().out

    assert wired.witness() == before, "a read-only form wrote something"
    assert wired.rows() == []
    if form[:1] == ("--show",):
        # The control for the probe test: `--show` carries all three sentinels,
        # because it prints the request this configuration would really send.
        assert all(mark in out for mark in SENTINELS), out
        assert "Nothing was sent and nothing was written" in out
    elif form[:1] == ("--queue",):
        assert "Nothing written at all" in out
        assert "posting 3" in out and "posting 1" in out
    else:
        assert "Nothing was sent and nothing was written: this is a report." in out


def test_the_bare_report_prints_the_five_keys_and_tells_the_two_queues_apart(
        wired, capsys):
    """The report, read as a report: the five keys under their own names, and the
    confusion met more often than any other in this feature - `queue` and
    `coverage["waiting"]` are different numbers.
    """
    for pid in (1, 2, 3):
        wired.posting(pid)

    assert wired.ai() == 0
    out = capsys.readouterr().out

    assert "queue    : 0 posting(s)" in out, \
        "every posting here is standing, so the automatic queue is empty"
    assert "queued   : 0 requested row(s) a worker could take next" in out
    assert "clearable: 0 requested row(s) --unqueue would cancel" in out
    assert "more than queued" not in out, \
        "the two agree here, so the clause explaining a difference is not printed"
    assert "coverage : reviewed 0, stale 0, failed 0, waiting 3" in out
    assert "coverage waiting (3) is NOT queue (0)" in out
    assert "cap.used : 0 of 40" in out and "**charged**, not attempted" in out
    assert "error    : none recorded" in out
    assert "error_at : -" in out


def test_apply_on_a_form_it_does_not_apply_to_says_so_instead_of_ignoring_it(
        wired, capsys):
    """`--apply` is only read by `--queue`, `--unqueue` and `--retry`; on any other
    form argparse accepts it and nothing happens, which is how a reader comes away
    believing they applied something. It is said out loud.
    """
    wired.posting(1)

    assert wired.ai("--apply") == 0
    assert ("--apply means something only with --queue, --unqueue or --retry"
            in capsys.readouterr().out)
    assert wired.rows() == []

    assert wired.ai("--queue", "1") == 0
    assert "--apply means something only" not in capsys.readouterr().out, \
        "and it is not said where --apply would have meant something"


# ---- what --queue writes ----------------------------------------------------------

def test_queue_three_writes_three_requested_rows_and_a_second_time_adds_none(
        wired, monkeypatch, capsys):
    """Three `requested` rows, trigger `backlog`, no model call - and queueing
    the same three again adds nothing, because a posting with an open row of its own is
    not a candidate.
    """
    for pid in (1, 2, 3):
        wired.posting(pid)
    monkeypatch.setattr(providers, "send", exploding_send)

    assert wired.ai("--queue", "3", "--apply") == 0
    out = capsys.readouterr().out
    assert "3 requested row(s) written, trigger 'backlog'" in out
    assert "No model was called here" in out

    rows = wired.rows()
    assert [row["outcome"] for row in rows] == ["requested"] * 3
    assert [row["trigger"] for row in rows] == ["backlog"] * 3
    assert sorted(row["posting_id"] for row in rows) == [1, 2, 3]
    assert [row["posting_id"] for row in rows] == [3, 2, 1], "newest first"
    assert all(row["started_at"] is None and row["finished_at"] is None
               for row in rows), "requested is before anything is sent"
    assert wired.counts()["ai_input"] == 0, "nothing was composed, let alone sent"

    assert wired.ai("--queue", "3", "--apply") == 0
    assert "nothing: every open workable posting" in capsys.readouterr().out
    assert len(wired.rows()) == 3, "a second queue of the same three adds none"


def test_queue_reaches_the_standing_set_that_the_automatic_trigger_never_can(
        wired, monkeypatch, capsys):
    """The standing set, which the worst defect of this command was about.

    The baseline is armed at the latest stopped run, so every posting that existed when
    the review was switched on is below it for ever and `trigger="new"` can never see
    one. `--queue` is the only way to them, and the set it offers must be **exactly**
    that unreachable set - not a subset, and not something else.
    """
    standing = {wired.posting(1, first_seen_run=1), wired.posting(2, first_seen_run=2),
                wired.posting(3, first_seen_run=6)}
    monkeypatch.setattr(providers, "send", exploding_send)

    # The control: the automatic trigger cannot reach any of them, with no bound of its
    # own in the way - the whole population is offered to it and it takes nothing.
    assert worker._queue(wired.conn, limit=worker._ALL, trigger="new") == []
    assert store.coverage(wired.conn)["waiting"] == 3, "and they are all waiting"

    assert wired.ai("--queue", "3", "--apply") == 0
    capsys.readouterr()

    assert {row["posting_id"] for row in wired.rows()} == standing
    assert [row["trigger"] for row in wired.rows()] == ["backlog"] * 3


# ---- what --unqueue writes, and what it costs -------------------------------------

def _open_row(wired, posting_id, *, trigger="reader"):
    """A `running` row for a posting: an attempt in flight, not a queued one."""
    review_id = store.request(wired.conn, posting_id, trigger, now=NOW)
    store.start(wired.conn, review_id,
                {"request_hash": "r-hash", "uncut_hash": "u-hash"}, now=NOW)
    return review_id


def _finished_row(wired, posting_id):
    review_id = store.request(wired.conn, posting_id, "reader", now=NOW)
    store.start(wired.conn, review_id,
                {"request_hash": "r-hash", "uncut_hash": "u-hash"}, now=NOW)
    store.finish(wired.conn, review_id, "timeout",
                 {"error": "the server said nothing"}, now=NOW)
    return review_id


def test_unqueue_cancels_the_requested_rows_only_and_costs_no_attempt(
        wired, monkeypatch, capsys):
    """A `running` row is an attempt in flight - the minutes are already spent
    and an answer may still arrive - so it is never cancelled. A finished one is never
    rewritten at all. And cancelling costs nothing: no attempt of the posting, no
    `failed` bucket, no model call.
    """
    for pid in (1, 2, 3):
        wired.posting(pid)
    monkeypatch.setattr(providers, "send", exploding_send)
    assert wired.ai("--queue", "1", "--apply") == 0        # posting 3, requested
    running = _open_row(wired, 1)
    finished = _finished_row(wired, 2)
    capsys.readouterr()

    attempts_before = store.attempts(wired.conn, 2, "r-hash")
    coverage_before = store.coverage(wired.conn)
    assert attempts_before == 1, "the timeout is a failure of the posting"

    assert wired.ai("--unqueue") == 0
    dry = capsys.readouterr().out
    assert "1 attempt(s) asked for and not started" in dry
    assert "Nothing changed" in dry
    assert [row["outcome"] for row in wired.rows()] == \
        ["requested", "running", "timeout"], "the preview changed nothing"

    assert wired.ai("--unqueue", "--apply") == 0
    out = capsys.readouterr().out
    assert "1 cancelled" in out
    assert "nothing is deleted" in out

    outcomes = {row["id"]: row["outcome"] for row in wired.rows()}
    assert [row["outcome"] for row in wired.rows()] == \
        ["cancelled", "running", "timeout"]
    assert outcomes[running] == "running", "a call in flight is not cancelled"
    assert outcomes[finished] == "timeout", "and a finished row is never rewritten"
    assert len(wired.rows()) == 3, "nothing was deleted"

    assert store.attempts(wired.conn, 2, "r-hash") == attempts_before, \
        "cancelling costs the posting no attempt"
    after = store.coverage(wired.conn)
    assert after["failed"] == coverage_before["failed"] == 0
    assert after["waiting"] == coverage_before["waiting"]
    assert after["in_flight"] == coverage_before["in_flight"] - 1, \
        "the cancelled posting is no longer in flight, so it is a candidate again"


def test_cancelled_is_a_word_in_the_vocabulary_and_in_no_failure_tuple(
        wired, monkeypatch, capsys):
    """`cancelled` is terminal and costs nothing, which is a claim about the
    vocabulary **and** about what the queries make of it: a posting whose only row is
    `cancelled` is `waiting`, is a candidate again, and is offered by `--queue` again.

    **What the queries make of it comes first here, deliberately.** Asserting that the
    word is absent from `POSTING_FAILURES` restates the constant and nothing more; what
    has to be true is that cancelling spends none of the posting's three attempts. The
    mutation that puts `cancelled` in that tuple is killed by `attempts() == 0`, which
    is a fact about a posting, and only then by the tuple itself.
    """
    wired.posting(1)
    monkeypatch.setattr(providers, "send", exploding_send)
    assert wired.ai("--queue", "1", "--apply") == 0
    assert wired.ai("--unqueue", "--apply") == 0
    capsys.readouterr()

    assert [row["outcome"] for row in wired.rows()] == ["cancelled"]
    assert store.attempts(wired.conn, 1, None) == 0, \
        "cancelling spends none of the posting's three attempts"
    assert store.coverage(wired.conn) == {"reviewed": 0, "stale": 0, "failed": 0,
                                          "waiting": 1, "in_flight": 0}
    assert store.candidates(wired.conn, baseline=0, latest_run=6, limit=10) == [1]

    assert wired.ai("--queue", "1") == 0
    assert "posting 1" in capsys.readouterr().out, "and it is offered again"

    assert store.CANCELLED == "cancelled"
    assert "cancelled" in store.OUTCOMES
    assert "cancelled" in store.TERMINAL_OUTCOMES
    assert "cancelled" not in store.POSTING_FAILURES
    assert "cancelled" not in store.ENDPOINT_FAILURES
    assert "cancelled" not in store.OPEN_OUTCOMES


def test_the_report_and_unqueue_agree_about_a_row_whose_posting_was_closed(
        wired, monkeypatch, capsys):
    """The shape measured on a copy of the real database, which no fixture here had:
    one `requested` row whose posting was then closed in run 43 and made unworkable.

    `status["queued"]` counts through `_queued` - what a worker could take - and
    `--unqueue` reaches every `requested` row, which is wider and deliberately so. Two
    numbers under one word is the defect met more often than any other in this
    feature, and here it was between **two commands a reader runs minutes apart**: the report
    said there were none waiting and `--unqueue` then cleared one. Both figures are now
    printed, named apart, and the difference is explained in the one case where it is
    not zero.
    """
    wired.posting(1)
    monkeypatch.setattr(providers, "send", exploding_send)
    assert wired.ai("--queue", "1", "--apply") == 0
    capsys.readouterr()
    # `posting.closed_run` is a foreign key into `run`, so the run that closed it has
    # to exist - run 43 is the one the measurement came from.
    wired.run_row(43)
    wired.close_posting(1, closed_run=43)

    # The control: a worker could never take this row, and it is still there.
    assert worker._queued(wired.conn) == []
    assert [row["outcome"] for row in wired.rows()] == ["requested"]

    # What the operator reads comes first, because that is where the two numbers
    # disagreed; the dict below is the same claim one level down.
    assert wired.ai() == 0
    report = capsys.readouterr().out
    assert "queued   : 0 requested row(s) a worker could take next" in report
    assert "clearable: 1 requested row(s) --unqueue would cancel" in report
    assert ("1 more than queued, because their postings have been closed or made "
            "unworkable since they were queued") in report
    state = wired.status()
    assert state["queued"] == 0 and state["clearable"] == 1

    assert wired.ai("--unqueue") == 0
    preview = capsys.readouterr().out
    assert "clearable: 1 attempt(s) asked for and not started" in preview
    assert "0 of them a worker could take next, which is the report's 'queued'" in \
        preview
    assert ("the other 1 have a posting that has been closed or made unworkable "
            "since it was queued") in preview
    assert "ai_review 1  posting 1  trigger backlog  - no worker will ever reach " \
        "this one" in preview

    # And what the report says about this form is true: it really does clear it.
    assert wired.ai("--unqueue", "--apply") == 0
    capsys.readouterr()
    assert [row["outcome"] for row in wired.rows()] == ["cancelled"]
    cleared = wired.status()
    assert cleared["queued"] == 0 and cleared["clearable"] == 0


# ---- the drain -------------------------------------------------------------------

def test_a_queued_row_is_worked_by_the_drain_and_by_the_loop_and_keeps_its_trigger(
        wired, monkeypatch, capsys):
    """The CLI writes rows and something else works them, which is the only
    shape in which a reader's batch of twenty-five survives: neither a terminal nor an
    HTTP request can be held open across that many model calls.

    Both workers are measured - `--drain` in the foreground and one cycle of the
    worker's own `loop` - and the row keeps **its own** trigger, `backlog`, whatever
    the drain's, because the day's automatic budget is not what a reader's request
    spends.
    """
    wired.posting(1)
    wired.posting(2)
    sender = Recorder()
    monkeypatch.setattr(providers, "send", sender)

    assert wired.ai("--queue", "2", "--apply") == 0
    assert len(sender.calls) == 0, "queueing calls no model"
    capsys.readouterr()

    assert wired.ai("--drain", "--limit", "1") == 0
    out = capsys.readouterr().out
    assert "reviewed : 1 posting(s)" in out
    assert "ok             1" in out
    assert "left     : 1 attempt(s) still pending" in out
    assert len(sender.calls) == 1

    # And the worker's own thread works the other one, through the same rows.
    stop = threading.Event()

    def sleep(seconds):
        stop.set()

    worker.loop(str(wired.root), config_dir=str(wired.config_dir), stop=stop,
                sleep=sleep)

    assert len(sender.calls) == 2, "the loop worked the second queued row"
    rows = wired.rows()
    assert [row["outcome"] for row in rows] == ["ok", "ok"]
    assert [row["trigger"] for row in rows] == ["backlog", "backlog"], \
        "a queued row carries its own trigger, whoever works it"
    assert {row["posting_id"] for row in rows} == {1, 2}
    assert store.coverage(wired.conn)["reviewed"] == 2

    # And a drain reaches a posting nobody queued, which is the other half of
    # `trigger="backlog"`: with the drain's own trigger set to `new`, the baseline
    # would put this posting out of reach and the command would report "done" having
    # done nothing. `--drain` is the foreground form of `--queue`, not of the thread.
    wired.posting(3)
    assert wired.ai("--drain", "--limit", "1") == 0
    out = capsys.readouterr().out
    assert "reviewed : 1 posting(s) [3]" in out, out
    assert [row["trigger"] for row in wired.rows()] == ["backlog"] * 3


def test_the_drain_refuses_while_run_lock_exists_and_says_which_and_since_when(
        wired, monkeypatch, capsys):
    """The review may not slow a run or make one fail, so a long operation
    holding `run.lock` stops a drain - and the reader is told what is holding it and
    since when, because a feature that stops working must say so.

    The control is the second half: with the lock gone, the same drain reviews the same
    posting.

    **The clock here is the real one**, unlike the worker's tests, because the CLI reads
    it itself - so the lock is dated from that same clock. Dated in the past, as a first
    draft of this test had it, `blocked` reports the lock as **stale** instead (its
    other branch, measured below), and the test would have asserted a sentence the
    operator would never see for a lock a real run was holding.
    """
    wired.posting(1)
    sender = Recorder()
    monkeypatch.setattr(providers, "send", sender)
    assert wired.ai("--queue", "1", "--apply") == 0
    capsys.readouterr()
    held_since = worker._now()
    wired.lock(owner="cli:cron", started=held_since)

    assert wired.ai("--drain", "--limit", "1") == 3
    out = capsys.readouterr().out
    assert "reviewed : 0 posting(s)" in out
    assert "stopped  : run-lock" in out
    assert f"run.lock has been held by cli:cron since {held_since}" in out
    assert sender.calls == [], "and no model was called"
    assert [row["outcome"] for row in wired.rows()] == ["requested"]

    # A lock older than the staleness window still blocks, and says so differently:
    # nothing starts until it goes, and the next scheduled run clears it.
    old = (worker._moment(held_since) - worker.LIVE_RUN_WINDOW
           - timedelta(minutes=1)).isoformat(timespec="seconds")
    wired.lock(owner="cli:relabel", started=old)
    assert wired.ai("--drain", "--limit", "1") == 3
    stale = capsys.readouterr().out
    assert f"blocked by run.lock, held by cli:relabel since {old}" in stale
    assert "has probably died" in stale
    assert sender.calls == []

    wired.lock_path.unlink()
    assert wired.ai("--drain", "--limit", "1") == 0
    assert "reviewed : 1 posting(s)" in capsys.readouterr().out
    assert len(sender.calls) == 1


# ---- five defects, each measured before it was fixed ------------------------------

def test_unqueue_apply_does_not_call_an_open_posting_s_row_stranded(
        wired, monkeypatch, capsys):
    """Measured on the production copy: `takeable` was read **after**
    `unqueue(apply=True)` had cancelled everything, so it was always empty. Three rows
    were then labelled "its posting has been closed or made unworkable since", two of
    them falsely, under a count of 0 where the truth was 2 - the very defect this
    command had just been changed to fix, in the path that writes.

    Both postings here are open and workable, so the clause must not appear at all.
    """
    wired.posting(1)
    wired.posting(2)
    monkeypatch.setattr(providers, "send", exploding_send)
    assert wired.ai("--queue", "2", "--apply") == 0
    capsys.readouterr()

    assert wired.ai("--unqueue", "--apply") == 0
    out = capsys.readouterr().out

    assert "clearable: 2 attempt(s) asked for and not started" in out
    assert "2 of them a worker could take next, which is the report's 'queued'" in out
    assert "closed or made unworkable" not in out, \
        "no posting here is closed or unworkable, so nothing may say it is"
    assert "no worker will ever reach" not in out, out
    assert "2 cancelled" in out
    assert [row["outcome"] for row in wired.rows()] == ["cancelled", "cancelled"]


def test_unqueue_leaves_alone_a_row_a_worker_started_between_the_read_and_the_write(
        wired, monkeypatch, capsys):
    """The reason the guard is in the statement.

    `unqueue` reads the waiting rows once and writes them one at a time, each committed
    on its own, so a worker can call `store.start` in the window - and the window grows
    with the number of rows. Through `store.finish`, whose WHERE clause names only the
    id and whose trigger permits an UPDATE from `running`, that in-flight attempt was
    stamped `cancelled` with the words "Nothing was sent", which is false, and the
    worker's own `finish(ok)` then failed against an already terminal row: the model's
    answer lost twice over.

    `store.cancel` carries `AND outcome = 'requested'`, so the race changes nothing and
    is reported as a row missing from `cancelled`. The start is forced into the window
    here, which is the only way to measure it: the existing test used a row that was
    already `running` before `unqueue` read the table, which the old code also passed.
    """
    wired.posting(1)
    wired.posting(2)
    monkeypatch.setattr(providers, "send", exploding_send)
    assert wired.ai("--queue", "2", "--apply") == 0
    capsys.readouterr()
    first, second = (row["id"] for row in wired.rows())

    original = store.cancel
    started = []

    def start_one_first(conn, review_id, *, now, error):
        """A worker starting the *other* row while this one is being cancelled."""
        if not started:
            started.append(second)
            store.start(wired.conn, second,
                        {"request_hash": "r-hash", "uncut_hash": "u-hash"}, now=NOW)
        return original(conn, review_id, now=now, error=error)

    monkeypatch.setattr(store, "cancel", start_one_first)

    assert wired.ai("--unqueue", "--apply") == 0
    out = capsys.readouterr().out

    rows = {row["id"]: row for row in wired.rows()}
    assert rows[first]["outcome"] == "cancelled"
    assert rows[second]["outcome"] == "running", \
        "an attempt in flight is not cancelled by a clear-queue"
    assert rows[second]["error"] is None, \
        "and is not stamped with 'Nothing was sent', which would be false"
    assert rows[second]["finished_at"] is None
    assert "1 cancelled" in out
    assert "1 left alone: a worker had started them between the moment this read " \
        "the queue and the moment it wrote" in out

    # And the answer is not lost: that worker can still finish its own row.
    store.finish(wired.conn, second, "ok", {"reply": "{}"}, now=NOW)
    assert {row["id"]: row["outcome"] for row in wired.rows()}[second] == "ok"


def test_a_row_cancelled_under_a_running_drain_is_skipped_and_is_no_fault(
        wired, monkeypatch, capsys):
    """"Queue twenty-five, drain, think again, clear" is the sequence a
    reader will perform, and it used to end in a traceback and a permanent fault.

    `drain` reads what it will work once and then works it for up to N calls of ten
    minutes each. A row cancelled under it made `store.start` raise; `_close_open`
    could not close a `cancelled` row either, because the trigger refuses an UPDATE of
    a terminal one, so `ERROR_KEY` recorded "could not be closed", the id stayed in
    `_OPENED`, and the `ValueError` came out of `drain`. And because the worker keeps
    the last error across good cycles **on purpose**, a button press then showed on the
    page as a fault for ever.

    The clear is forced into the window the only way it happens in life: from inside
    the first model call, through a second connection, exactly as the page's button
    would.
    """
    for pid in (1, 2, 3):
        wired.posting(pid)
    calls = []

    def clear_the_queue_mid_call(provider, request, *, ids=(), **rest):
        calls.append(request)
        if len(calls) == 1:
            # The reader presses "Clear queue" while the first call is in flight.
            assert wired.ai("--unqueue", "--apply") == 0
        return providers.Answer(
            text=reply_text(request.reference), stopped="stop", cut_off=False,
            capped=False, status=200, seconds=0.5, model_reported="a-model:tag",
            prompt_tokens=101, output_tokens=42)

    monkeypatch.setattr(providers, "send", clear_the_queue_mid_call)
    assert wired.ai("--queue", "3", "--apply") == 0
    capsys.readouterr()

    assert wired.ai("--drain", "--limit", "3") == 0, "a button press is not a failure"
    out = capsys.readouterr().out

    assert len(calls) == 1, "the two cancelled rows cost no model call"
    assert "reviewed : 1 posting(s) [3]" in out, out
    assert ("skipped  : 2 queued row(s) cancelled while this drain was working them"
            in out), out
    assert "Traceback" not in out
    assert sorted(row["outcome"] for row in wired.rows()) == \
        ["cancelled", "cancelled", "ok"]

    # Nothing is left behind: no recorded error, and no id a later cycle would try to
    # close against a trigger that refuses it.
    assert store.state_get(wired.conn, worker.ERROR_KEY) is None
    assert store.state_get(wired.conn, worker.ERROR_AT_KEY) is None
    assert worker._OPENED == set()
    assert wired.ai() == 0
    assert "error    : none recorded" in capsys.readouterr().out


def test_a_queued_or_cancelled_row_is_not_an_attempt_and_a_running_one_is(
        wired, monkeypatch, capsys):
    """A queued or cancelled row is not an attempt, in both counters.

    Measured before the fix: `--queue 3 --apply` then `--unqueue --apply`, with no call
    made at all, printed `attempts : new 0, backlog 3, reader 0`, and a cancelled
    automatic row charged the daily cap - which contradicts `_charged`'s own docstring,
    "a call that never reached a model reviewed nothing".

    `running` stays counted, deliberately: a call in flight is a call, and a process
    that starts attempts and dies must not be able to exceed the day's cap unseen.
    """
    for pid in (1, 2, 3):
        wired.posting(pid)
    monkeypatch.setattr(providers, "send", exploding_send)

    assert wired.ai("--queue", "3", "--apply") == 0
    capsys.readouterr()
    assert wired.ai() == 0
    queued_report = capsys.readouterr().out
    assert "attempts : new 0, backlog 0, reader 0" in queued_report, \
        "a queued row is not an attempt at anything"
    assert "cap.used : 0 of 40" in queued_report
    # And they are not hidden either: they are reported by their own two names.
    assert "queued   : 3 requested row(s)" in queued_report
    assert "clearable: 3 requested row(s)" in queued_report

    assert wired.ai("--unqueue", "--apply") == 0
    capsys.readouterr()
    assert wired.ai() == 0
    cleared_report = capsys.readouterr().out
    assert "attempts : new 0, backlog 0, reader 0" in cleared_report
    assert "cap.used : 0 of 40" in cleared_report, \
        "clearing a queue spends nothing: no call was ever made"

    # **The cap counts `trigger='new'` alone, so the narrowing has to be measured
    # there too.** The rows above are `backlog`, which `_charged` never counted
    # whatever their outcome - so without this half the mutation that takes the
    # narrowing out of `_charged` survives, which is exactly what it did.
    automatic = store.request(wired.conn, 2, "new", now=worker._now())
    assert wired.status()["cap"]["used"] == 0, \
        "a requested row has reached no model, so the day has nothing to charge"
    assert wired.ai("--unqueue", "--apply") == 0
    capsys.readouterr()
    assert [row["outcome"] for row in wired.rows()
            if row["id"] == automatic] == ["cancelled"]
    assert wired.status()["cap"]["used"] == 0, \
        "and cancelling it charges nothing: the call was never made"

    # A call in flight is a call, and both counters see it.
    review_id = store.request(wired.conn, 1, "new", now=worker._now())
    store.start(wired.conn, review_id,
                {"request_hash": "r-hash", "uncut_hash": "u-hash"},
                now=worker._now())
    state = wired.status()
    assert state["triggers"]["new"] == 1
    assert state["cap"]["used"] == 1, "a running attempt is charged"


@pytest.mark.parametrize("form", [("--queue", "0"), ("--queue", "-1"),
                                  ("--queue", "0", "--apply"),
                                  ("--drain", "--limit", "0"),
                                  ("--drain", "--limit", "-1")],
                         ids=["queue-0", "queue-minus-1", "queue-0-apply",
                              "drain-0", "drain-minus-1"])
def test_a_number_that_means_nothing_is_refused_with_a_sentence(
        wired, monkeypatch, capsys, form):
    """`--queue 0` printed an uncaught `ValueError` traceback and exited 1
    by accident; `--drain --limit 0` was accepted **silently with exit 0**, reporting
    "reviewed 0, stopped limit", so a cron with a typo did nothing and called it
    success. Both are refused on purpose now, in one line, with nothing written.
    """
    wired.posting(1)
    monkeypatch.setattr(providers, "send", exploding_send)
    before = wired.witness()

    assert wired.ai(*form) == 1
    captured = capsys.readouterr()

    assert "Traceback" not in captured.err and "Traceback" not in captured.out
    assert captured.err.strip(), "and it says why, on stderr, in one line"
    if form[0] == "--queue":
        assert "nothing queued" in captured.err
        assert "there is deliberately no 'all'" in captured.err
    else:
        assert "--drain needs --limit N with N at least 1" in captured.err
    assert wired.witness() == before, "and nothing was written"


def test_a_queue_that_fails_half_way_says_what_it_already_wrote(
        wired, monkeypatch, capsys):
    """Each row is committed on its own precisely so that a
    partial queue is a real queue - so a failure on the second row must say that the
    first is queued, or the reader queues all three again.
    """
    for pid in (1, 2, 3):
        wired.posting(pid)
    monkeypatch.setattr(providers, "send", exploding_send)
    original = store.request
    seen = []

    def flaky(conn, posting_id, trigger, *, now):
        seen.append(posting_id)
        if len(seen) == 2:
            raise sqlite3.OperationalError("database is locked")
        return original(conn, posting_id, trigger, now=now)

    monkeypatch.setattr(store, "request", flaky)

    assert wired.ai("--queue", "3", "--apply") == 1
    captured = capsys.readouterr()

    assert "stopped after writing 1 of 3 requested row(s), which ARE queued" in \
        captured.err
    assert "database is locked" in captured.err
    assert "1 requested row(s) written, trigger 'backlog'" in captured.out
    assert "nothing is queued twice" in captured.out
    assert [row["outcome"] for row in wired.rows()] == ["requested"], \
        "the row it did write is really there"
    assert len(wired.rows()) == 1


# ---- the probe -------------------------------------------------------------------

def test_the_probe_sends_one_request_with_nothing_of_the_readers_in_it(
        wired, monkeypatch, capsys):
    """The probe answers one question - can this machine reach that model, with that
    dialect - from inside the container it is deployed in. So it carries the
    `provider` group and nothing else: not the brief, not a criterion, not an advert.

    Three sentinels are in the ordinary fixture, one in each, and `--show` prints all
    three (the test above), so their absence here is a measurement and not an accident
    of an empty configuration.
    """
    wired.posting(1)
    sender = Recorder()
    monkeypatch.setattr(providers, "send", sender)

    assert wired.ai("--probe") == 0
    out = capsys.readouterr().out

    assert len(sender.calls) == 1, "exactly one request"
    call = sender.calls[0]
    sent = call["request"].system + "\n" + call["request"].user
    for mark in SENTINELS:
        assert mark not in sent, f"{mark} reached the probe's request"
    assert call["request"].user.strip() == "Title:", "the advert is empty"
    assert call["provider"]["url"] == "http://127.0.0.1:11434", \
        "the provider group is the one thing it does carry: it is what is tested"
    assert call["ids"] == ("probe",)
    assert "result   : answered 200" in out
    assert "No row was written: a probe is not an attempt." in out
    assert wired.rows() == [] and wired.counts()["ai_input"] == 0

    # And it is the only form that sends without a queued row: these add no call.
    # `--drain` sends too, but only by working rows already queued, and its own tests
    # count those calls.
    for form in ((), ("--show", "1"), ("--queue", "1"), ("--unqueue",),
                 ("--unqueue", "--apply"), ("--retry", "1")):
        wired.ai(*form)
    capsys.readouterr()
    assert len(sender.calls) == 1


# ---- a broken file ---------------------------------------------------------------

def test_the_report_on_a_broken_file_prints_every_problem_exits_one_and_writes_nothing(
        wired, monkeypatch, capsys):
    """A cron reads the exit code, a person reads the problems, and neither is
    served by a command that says "fine" about a file it could not use.
    """
    wired.posting(1)
    loaded = wired.break_review_yaml()
    before = wired.witness()
    monkeypatch.setattr(providers, "send", exploding_send)

    assert wired.ai() == 1
    out = capsys.readouterr().out

    assert f"problems : {len(loaded.problems)}" in out
    for problem in loaded.problems:
        assert problem in out
    assert "enabled  : no" in out
    assert "blocked  : broken" in out
    assert wired.witness() == before, "and it wrote nothing"


# ---- no database: refused, and nothing created -----------------------------------

@pytest.mark.parametrize("form", [(), ("--show", "1"), ("--queue", "1", "--apply"),
                                  ("--unqueue", "--apply"),
                                  ("--drain", "--limit", "1"),
                                  ("--retry", "1", "--apply")],
                         ids=["report", "show", "queue", "unqueue", "drain", "retry"])
@pytest.mark.parametrize("empty_file", [False, True], ids=["missing", "empty"])
def test_with_no_database_every_form_refuses_and_creates_nothing(
        tmp_path, offline_config, monkeypatch, capsys, form, empty_file):
    """Every form but `--probe` opens the database through `store.connect`, which is
    `db.connect`: it makes the directory, opens the file and runs the schema. Against
    an empty root that **creates** a database, and every later check passes against
    nothing - which is why `vedetta check` reports a missing or empty file instead of
    opening it. So the command refuses, exit 1, before its one connection.

    A zero-byte file is the same fact as a missing one (`db.check`, `/health`): it is
    refused too, and left at zero bytes.
    """
    (Path(offline_config) / "review.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")
    db_file = Path(config_mod.load(tmp_path, offline_config).db_path)
    if empty_file:
        db_file.parent.mkdir(parents=True)
        db_file.write_bytes(b"")
    else:
        assert not db_file.parent.exists(), "the control: an empty root"
    monkeypatch.setattr(providers, "send", exploding_send)

    code = cli_mod.main(["--root", str(tmp_path), "--config-dir", offline_config,
                         "ai-review", *form])
    captured = capsys.readouterr()

    # What is on disk first: it is the claim, and the exit code only reports it.
    if empty_file:
        assert db_file.stat().st_size == 0, "the empty file was given a schema"
        assert sorted(p.name for p in db_file.parent.iterdir()) == [db_file.name]
    else:
        assert not db_file.exists(), "the database was created"
        assert not db_file.parent.exists(), "and so was its directory"
    assert code == 1
    assert "no database at" in captured.err and "Nothing was created" in captured.err
    assert "Traceback" not in captured.err


# ---- off means off, and what each form says about it ------------------------------

def test_unqueue_apply_clears_a_queue_while_the_review_is_off(
        wired, monkeypatch, capsys):
    """While the review is off the page's clear button answers a plain 404 (ADR-0018,
    A7), so rows queued before it was switched off sit inert: no worker runs to take
    them. `--unqueue --apply` is the one way left to clear them, and it works only
    because it asks nothing about `enabled`.
    """
    wired.posting(1)
    wired.posting(2)
    monkeypatch.setattr(providers, "send", exploding_send)
    assert wired.ai("--queue", "2", "--apply") == 0
    capsys.readouterr()

    (Path(wired.config_dir) / "review.yaml").unlink()
    assert not settings_mod.load(wired.config_dir).exists, "the control: it is off"

    assert wired.ai("--unqueue", "--apply") == 0
    out = capsys.readouterr().out
    assert "enabled  : no" in out
    assert "2 cancelled" in out
    assert [row["outcome"] for row in wired.rows()] == ["cancelled", "cancelled"]


def test_the_report_with_no_review_yaml_says_there_is_none_and_never_the_example(
        wired, capsys):
    """`settings.load` no longer falls back to the example: with no `review.yaml` the
    review is off, and the example beside it is never read in its place (ADR-0018,
    A7). The `file` line says exactly that, and names no file that was not read.
    """
    wired.posting(1)
    (Path(wired.config_dir) / "review.yaml").unlink()
    (Path(wired.config_dir) / "review.example.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")
    before = wired.witness()

    assert wired.ai() == 0, "a review that is switched off is not a fault"
    out = capsys.readouterr().out

    review_yaml = Path(wired.config_dir) / "review.yaml"
    assert f"file     : none - there is no {review_yaml}, so the review is off" in out
    assert "the example beside it is never read in its place" in out
    assert "review.example.yaml" not in out, "the example is not the file read"
    assert "enabled  : no" in out, "an enabled example enables nothing"
    assert "blocked  : disabled" in out
    assert wired.witness() == before


def test_the_probe_with_no_review_yaml_says_so_and_sends_nothing(
        wired, monkeypatch, capsys):
    """With no `review.yaml` there is no `provider` group to test, and the example
    beside it is not one (ADR-0018, A7). Sending a request with an empty group would
    only come back as a "misconfigured" that names no cause; the probe says what is
    missing instead, sends nothing, and exits 1, because it got no answer.

    The example here is a complete enabled file, so a fallback to it would send.
    """
    (Path(wired.config_dir) / "review.yaml").unlink()
    (Path(wired.config_dir) / "review.example.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")
    sender = Recorder()
    monkeypatch.setattr(providers, "send", sender)

    def no_socket(*args, **kwargs):
        raise AssertionError("the probe with no review.yaml may not open a socket")

    monkeypatch.setattr(socket, "socket", no_socket)

    assert wired.ai("--probe") == 1
    out = capsys.readouterr().out

    review_yaml = Path(wired.config_dir) / "review.yaml"
    assert f"probe    : nothing sent. There is no {review_yaml}" in out
    assert "no 'provider' group to test" in out
    assert sender.calls == [], "nothing was sent"
    assert wired.rows() == []


def test_the_drain_s_help_says_it_reads_review_yaml_once(capsys):
    """A foreground drain is not the interface's thread: it reads `review.yaml` once,
    when it starts, so switching the review off does not stop it (ADR-0018, A7). Its
    help says so, where the person starting one reads it.
    """
    with pytest.raises(SystemExit) as raised:
        cli_mod.main(["ai-review", "--help"])
    assert raised.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert ("It reads review.yaml once, when it starts: switching the review off "
            "does not stop a drain already running") in help_text


# ---- --retry: one retired posting, asked for again by a person ----------------------

def _ok_row_of_the_current_text(wired, posting_id):
    """An `ok` row whose `uncut_hash` is the posting's current one: its text reviewed."""
    digest = store._uncut_hash(f"Engineer {posting_id}", "Dublin, Ireland", TEXT,
                               ORIGIN)
    review_id = store.request(wired.conn, posting_id, "backlog", now=NOW)
    store.start(wired.conn, review_id,
                {"request_hash": "r-hash", "uncut_hash": digest}, now=NOW)
    store.finish(wired.conn, review_id, "ok", {"reply": "{}"}, now=NOW)
    return review_id


def _retire(wired, posting_id):
    """Three failures of the posting: retired from every path that picks (A2)."""
    for _ in range(store.MAX_ATTEMPTS):
        _finished_row(wired, posting_id)
    record = next(r for r in store._population(wired.conn) if r["id"] == posting_id)
    assert record["spent"], "the control: the posting is retired"


def test_retry_previews_without_apply_and_writes_nothing(wired, monkeypatch, capsys):
    wired.posting(1)
    _retire(wired, 1)
    monkeypatch.setattr(providers, "send", exploding_send)
    before = wired.witness()

    assert wired.ai("--retry", "1") == 0
    out = capsys.readouterr().out

    assert "retry    : posting 1  Engineer 1 is retired" in out
    assert "Nothing written at all" in out and "--apply" in out
    assert "--apply means something only" not in out
    assert wired.witness() == before, "the preview wrote something"


def test_retry_apply_writes_exactly_one_reader_row_and_calls_no_model(
        wired, monkeypatch, capsys):
    wired.posting(1)
    wired.posting(2)
    _retire(wired, 1)
    monkeypatch.setattr(providers, "send", exploding_send)
    rows_before = wired.rows()
    counts_before = wired.counts()

    assert wired.ai("--retry", "1", "--apply") == 0
    out = capsys.readouterr().out

    new = [row for row in wired.rows() if row not in rows_before]
    assert len(new) == 1, new
    assert (new[0]["posting_id"], new[0]["trigger"], new[0]["outcome"]) == \
        (1, "reader", "requested")
    assert new[0]["started_at"] is None and new[0]["finished_at"] is None
    assert wired.counts()["ai_review"] == counts_before["ai_review"] + 1
    assert wired.counts()["ai_input"] == counts_before["ai_input"], "nothing composed"
    assert f"1 requested row written (ai_review {new[0]['id']}), trigger 'reader'" in out
    assert "No model was called here" in out


def test_a_retried_posting_is_worked_by_the_drain_and_not_charged_to_the_cap(
        wired, monkeypatch, capsys):
    """The row `--retry` opens is worked although the posting is retired - a queued
    row is somebody having asked - and the day's automatic cap neither charges it nor
    holds it back when the day is already spent (ADR-0018, A8). A success clears the
    posting's count.
    """
    wired.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    wired.posting(1)
    wired.posting(2)
    _retire(wired, 1)
    # The automatic day is spent by one `new` review of the other posting, today.
    spent = store.request(wired.conn, 2, "new", now=worker._now())
    store.start(wired.conn, spent, {"request_hash": "r-hash", "uncut_hash": "u-hash"},
                now=worker._now())
    store.finish(wired.conn, spent, "ok", {"reply": "{}"}, now=worker._now())
    assert wired.status()["cap"] == {"limit": 1, "used": 1, "remaining": 0}
    assert wired.status()["blocked"].reason == "cap", "the control: the day is spent"
    sender = Recorder()
    monkeypatch.setattr(providers, "send", sender)

    assert wired.ai("--retry", "1", "--apply") == 0
    assert wired.ai("--drain", "--limit", "1") == 0
    out = capsys.readouterr().out

    assert "reviewed : 1 posting(s) [1]" in out, out
    assert len(sender.calls) == 1
    last = wired.rows()[-1]
    assert (last["posting_id"], last["trigger"], last["outcome"]) == (1, "reader", "ok")
    state = wired.status()
    assert state["cap"] == {"limit": 1, "used": 1, "remaining": 0}, \
        "the reader's attempt is not charged to the day"
    assert state["triggers"]["reader"] == 1, "and it is not invisible either"
    assert store.coverage(wired.conn)["failed"] == 0, "its success clears the count"


def _retired_posting(wired):
    """The fixture's file, enabled: posting 1 retired and nothing else in the way."""
    wired.posting(1)
    _retire(wired, 1)


def _no_review_yaml(wired):
    _retired_posting(wired)
    (Path(wired.config_dir) / "review.yaml").unlink()


def _not_enabled(wired):
    _retired_posting(wired)
    wired.review_yaml(enabled=False)


def _problems(wired):
    _retired_posting(wired)
    wired.break_review_yaml()


def _not_retired(wired):
    wired.posting(1)


def _in_flight(wired):
    _retired_posting(wired)
    store.request(wired.conn, 1, "reader", now=NOW)


def _closed(wired):
    _retired_posting(wired)
    wired.run_row(43)
    wired.close_posting(1, closed_run=43)


def _unworkable(wired):
    _retired_posting(wired)
    wired.raw.execute("UPDATE posting SET workable = 0 WHERE id = 1")
    wired.raw.commit()


def _no_such_posting(wired):
    _retired_posting(wired)
    wired.ai_target = "99"


def _current_text_reviewed(wired):
    """Reviewed `ok` on the words stored now, and three failures after it: retired,
    and yet there is nothing to try again. The shape a text changed back leaves."""
    wired.posting(1)
    _ok_row_of_the_current_text(wired, 1)
    _retire(wired, 1)


@pytest.mark.parametrize("setup, says", [
    (_no_review_yaml, "there is no review.yaml, so the review is off"),
    (_not_enabled, "'enabled' is not true in review.yaml, so the review is off"),
    (_problems, "problem(s), listed above, so no worker would take a row"),
    (_not_retired, "is not retired: it is still a candidate"),
    (_in_flight, "already has a requested or running attempt"),
    (_closed, "is no longer open and workable"),
    (_unworkable, "is no longer open and workable"),
    (_no_such_posting, "there is no posting 99"),
    (_current_text_reviewed, "current text already has an ok review"),
], ids=["no-review-yaml", "not-enabled", "problems", "not-retired", "in-flight",
        "closed", "unworkable", "no-such-posting", "current-text-reviewed"])
@pytest.mark.parametrize("apply", [False, True], ids=["preview", "apply"])
def test_retry_refuses_with_exit_one_a_reason_and_nothing_written(
        wired, monkeypatch, capsys, setup, says, apply):
    """ADR-0018, A8: each case in which there is nothing a person should be able to
    ask for, refused with exit 1 and a sentence, writing nothing - the preview
    included, since a preview that says "would" about a refused row is a promise the
    `--apply` would break.

    Each setup trips one refusal and no other, so removing that refusal lets the row
    be written: the posting is retired in every case but `not-retired`, nothing is in
    flight but in `in-flight`, and so on.
    """
    wired.ai_target = "1"
    setup(wired)
    monkeypatch.setattr(providers, "send", exploding_send)
    before = wired.witness()
    rows_before = wired.rows()

    code = wired.ai("--retry", wired.ai_target, *(("--apply",) if apply else ()))
    captured = capsys.readouterr()

    assert wired.rows() == rows_before, "a refused retry wrote a row"
    assert wired.witness() == before, "a refused retry wrote something"
    assert code == 1
    assert says in captured.err, captured.err
    assert "Nothing was written" in captured.err
    assert "Traceback" not in captured.err


def test_two_retries_at_once_open_one_reader_row_and_the_second_is_told_why(
        wired, monkeypatch):
    """"Try again" pressed twice, or pressed while `--retry --apply` runs: two askers
    with a connection each. Checked first and written after, both passed the check
    and the posting got two `reader` rows - two attempts where a person asked for one.

    The interleaving is released, not hoped for, as in the lease's own test: the
    first asker's read of the population starts the second asker, in a thread with
    its own connection, and then waits for it to finish. With the check and the
    write in one BEGIN IMMEDIATE the second cannot finish - it waits on the write
    lock - so the wait runs out, the first writes and commits, and the second reads
    that row and is refused as in flight. Without the transaction the second
    finishes inside the wait and the first writes a second row on what it read
    before.
    """
    _retired_posting(wired)
    rows_before = wired.rows()
    first = wired.conn
    original = store._population
    outcome = {}
    ready, go, done = threading.Event(), threading.Event(), threading.Event()

    def ask_second():
        second = store.connect(wired.cfg.db_path)
        try:
            ready.set()
            go.wait(10)
            outcome["second"] = store.retry(second, 1, now=NOW)
        finally:
            second.close()
            done.set()

    thread = threading.Thread(target=ask_second)
    thread.start()
    ready.wait(10)

    def barrier(conn):
        records = original(conn)
        if conn is first and not go.is_set():
            go.set()
            done.wait(1.0)
        return records

    monkeypatch.setattr(store, "_population", barrier)
    outcome["first"] = store.retry(first, 1, now=NOW)
    thread.join(60)
    monkeypatch.setattr(store, "_population", original)

    readers = [row for row in wired.rows() if row not in rows_before]
    assert [(row["posting_id"], row["trigger"], row["outcome"])
            for row in readers] == [(1, "reader", "requested")], readers
    assert outcome["first"] == (readers[0]["id"], None)
    review_id, why = outcome["second"]
    assert review_id is None
    assert "already has a requested or running attempt" in why, why
    assert not first.in_transaction, "the write lock was given back"


def test_retry_apply_checks_again_where_it_writes_and_a_press_in_between_is_refused(
        wired, monkeypatch, capsys):
    """`--retry --apply` reads the rule once for its sentence and the title, and the
    page's "Try again" can be pressed after that read and before the write. So the
    write goes through `store.retry`, which asks the rule again inside its
    transaction: the press in between is the row, and this one is refused as in
    flight. Writing with `store.request` after the first read made that two rows.
    """
    _retired_posting(wired)
    monkeypatch.setattr(providers, "send", exploding_send)
    rows_before = wired.rows()
    original = store.retry_refusal
    pressed = []

    def then_the_page_is_pressed(conn, posting_id):
        why = original(conn, posting_id)
        if not pressed:
            pressed.append(store.request(wired.conn, posting_id, "reader", now=NOW))
        return why

    monkeypatch.setattr(store, "retry_refusal", then_the_page_is_pressed)
    code = wired.ai("--retry", "1", "--apply")
    captured = capsys.readouterr()

    new = [row for row in wired.rows() if row not in rows_before]
    assert [row["id"] for row in new] == pressed, "a second reader row was written"
    assert code == 1
    assert "already has a requested or running attempt" in captured.err, captured.err
    assert "Nothing was written" in captured.err


def test_retry_apply_on_a_database_locked_throughout_exits_three_and_writes_nothing(
        wired, monkeypatch, capsys):
    """Somebody else holding the write lock for the whole busy timeout is "somebody
    else is working, try later" - the drain's exit 3 - and not a traceback.
    """
    _retired_posting(wired)
    monkeypatch.setattr(providers, "send", exploding_send)
    monkeypatch.setattr(store, "BUSY_TIMEOUT_MS", 50)
    rows_before = wired.rows()

    wired.raw.execute("BEGIN IMMEDIATE")
    try:
        code = wired.ai("--retry", "1", "--apply")
    finally:
        wired.raw.rollback()
    captured = capsys.readouterr()

    assert wired.rows() == rows_before, "a locked retry wrote a row"
    assert code == 3
    assert "the database stayed locked" in captured.err, captured.err
    assert "Nothing was written" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("setup, says", [
    (_no_review_yaml, "there is no review.yaml, so the review is off"),
    (_not_enabled, "'enabled' is not true in review.yaml, so the review is off"),
    (_problems, "problem(s), listed above, so no worker would take a row"),
], ids=["no-review-yaml", "not-enabled", "problems"])
@pytest.mark.parametrize("apply", [False, True], ids=["preview", "apply"])
def test_queue_is_refused_while_the_review_is_off_and_writes_nothing(
        wired, monkeypatch, capsys, setup, says, apply):
    """Off means off (ADR-0018, A7): a row queued while the review is off, or while
    its file has problems, is a row no worker takes. So `--queue` is refused before
    the database is opened, exit 1, as `--retry` is - its preview too, which would
    otherwise list what "would be queued" by a review that queues nothing.
    `--unqueue` stays allowed, and is tested above.
    """
    setup(wired)
    wired.posting(2)
    monkeypatch.setattr(providers, "send", exploding_send)
    before = wired.witness()
    rows_before = wired.rows()

    code = wired.ai("--queue", "2", *(("--apply",) if apply else ()))
    captured = capsys.readouterr()

    assert wired.rows() == rows_before, "a refused queue wrote a row"
    assert wired.witness() == before, "a refused queue wrote something"
    assert code == 1
    assert "nothing done for --queue 2: " in captured.err, captured.err
    assert f"{says}. Nothing was written." in captured.err, captured.err
    assert "queue    :" not in captured.out, "and it listed what it would queue"
    assert "Traceback" not in captured.err
