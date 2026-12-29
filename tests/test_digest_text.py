"""Every digest text `dispatch` composes is kept, with what was done with it.

The table is `digest_text` (vedetta/db.py); its SQL lives in vedetta/digest/dispatch.py.
What these tests hold down, in the order the code meets it:

- the row is written AFTER the delivery step on every path (the outbox file, the SMTP
  send), so a row never claims an outcome that did not happen;
- keeping the text never stops, repeats or unrecords a delivery: a write that fails
  only adds a sentence to the outcome's detail, or a line on stderr;
- `sent_at` is set only after a delivery is recorded, and `vedetta outbox --sent N`
  stamps the latest text queued for run N and nothing else;
- `vedetta digest --run N --as-sent` prints the kept text and writes nothing;
- the run page shows it, escaped;
- the REBUILT banner says what a rebuilt digest does not carry.

Rows are read through a FRESH connection to the file, never through the connection
`dispatch` wrote with: an INSERT that was never committed is invisible there, as it
would be to the next process.
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import time

import pytest

import form_token

from vedetta import cli
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta.digest import dispatch, mail, outbox, rebuild, render


# --------------------------------------------------------------------- helpers

@pytest.fixture()
def setup(tmp_path, offline_config):
    cfg = config_mod.load(tmp_path, offline_config)
    cfg.test_config_dir = offline_config   # for `_cli`, which runs the real command
    conn = db_mod.connect(cfg.db_path)
    yield cfg, conn
    conn.close()


def _run(conn, started="2026-12-01T05:00:00+00:00") -> int:
    run_id = conn.execute(
        "INSERT INTO run (started_at, trigger, state) VALUES (?, 'manual', 'finished') "
        "RETURNING id", (started,)).fetchone()[0]
    conn.commit()
    return run_id


def _report(run_id, seeding=False, rebuilt=False):
    report = {"run_id": run_id, "seeding": seeding, "polls": [], "new": [],
              "seeded": [], "excluded": [], "excluded_reasons": {}, "closed": 0,
              "sources": 3, "unwatched": []}
    if rebuilt:
        report["rebuilt"] = True
    return report


def _rows(cfg) -> list[dict]:
    """Every kept text, through a connection of its own."""
    fresh = sqlite3.connect(str(cfg.db_path))
    fresh.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in fresh.execute("SELECT * FROM digest_text ORDER BY id")]
    finally:
        fresh.close()


def _digest_sent(cfg, run_id) -> int:
    fresh = sqlite3.connect(str(cfg.db_path))
    try:
        return fresh.execute("SELECT digest_sent FROM run WHERE id = ?",
                             (run_id,)).fetchone()[0]
    finally:
        fresh.close()


def _smtp(cfg, monkeypatch, send):
    """The SMTP transport, with `send` in place of the real one: nothing is mailed."""
    cfg.settings.setdefault("digest", {})["transport"] = "smtp"
    monkeypatch.setattr(mail, "send", send)


class FakeSend:
    def __init__(self):
        self.calls = []

    def __call__(self, subject, body, settings):
        self.calls.append((subject, body))
        return "sent to 1 recipient(s) via smtp.example.invalid:587"


def _refuse(conn, when: str, temp: bool = True) -> None:
    """Make every INSERT or UPDATE of `digest_text` fail, inside SQLite itself."""
    conn.execute(
        f"CREATE {'TEMP ' if temp else ''}TRIGGER refuse_{when.lower()} BEFORE {when} "
        f"ON digest_text BEGIN SELECT RAISE(ABORT, 'refused by the test'); END")
    conn.commit()


def _cli(cfg, *argv) -> int:
    return cli.main(["--root", str(cfg.root), "--config-dir", cfg.test_config_dir, *argv])


def _stamp(composed: str) -> bool:
    """An ISO stamp in UTC, as the other stamps of the database."""
    from datetime import datetime
    return datetime.fromisoformat(composed).utcoffset().total_seconds() == 0


# --------------------------------------------- one row per outcome, committed

def test_a_queued_digest_is_kept_with_no_delivery_time(setup):
    cfg, conn = setup
    run_id = _run(conn)
    outcome = dispatch.dispatch(conn, cfg, _report(run_id))
    assert outcome.action == "queued"
    assert outcome.detail.startswith("digest queued for the host transport: ")
    assert not outcome.detail.endswith(dispatch.NOT_KEPT)
    rows = _rows(cfg)
    assert [(r["run_id"], r["action"], r["rebuilt"], r["sent_at"]) for r in rows] == [
        (run_id, "queued", 0, None)]
    assert _stamp(rows[0]["composed_at"])


def test_a_sent_digest_is_kept_and_stamped_after_the_send(setup, monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)
    send = FakeSend()
    _smtp(cfg, monkeypatch, send)
    outcome = dispatch.dispatch(conn, cfg, _report(run_id))
    assert outcome.action == "sent"
    assert outcome.detail == "sent to 1 recipient(s) via smtp.example.invalid:587"
    assert len(send.calls) == 1
    rows = _rows(cfg)
    assert [(r["run_id"], r["action"], r["rebuilt"]) for r in rows] == [
        (run_id, "sent", 0)]
    assert rows[0]["sent_at"] is not None and _stamp(rows[0]["sent_at"])
    assert _digest_sent(cfg, run_id) == 1
    assert outbox.pending(cfg.db_path) == []


def test_an_unsendable_digest_is_queued_then_kept(setup, monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)

    def not_configured(subject, body, settings):
        raise mail.MailNotConfigured("missing: host")

    _smtp(cfg, monkeypatch, not_configured)
    outcome = dispatch.dispatch(conn, cfg, _report(run_id))
    assert outcome.action == "unsendable"
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [run_id]
    assert [(r["action"], r["sent_at"]) for r in _rows(cfg)] == [("unsendable", None)]
    assert _digest_sent(cfg, run_id) == 0


def test_a_fully_seeded_run_keeps_one_skipped_row(setup):
    cfg, conn = setup
    run_id = _run(conn)
    outcome = dispatch.dispatch(conn, cfg, _report(run_id, seeding=True))
    assert outcome.action == "skipped"
    assert outbox.pending(cfg.db_path) == []
    assert [(r["run_id"], r["action"], r["sent_at"]) for r in _rows(cfg)] == [
        (run_id, "skipped", None)]


def _store_a_posting(conn, run_id, title="Platform Engineer"):
    employer_id = conn.execute(
        "INSERT INTO employer (key, display_name, channel) VALUES (?,?,?) RETURNING id",
        ("example-co", "Example Co", "private")).fetchone()[0]
    conn.execute(
        "INSERT INTO posting (employer_id, title, title_norm, location, location_norm, "
        "url, first_seen_run, last_seen_run) VALUES (?,?,?,?,?,?,?,?)",
        (employer_id, title, title.lower(), "Dublin, Ireland", "dublin ireland",
         "https://jobs.example.invalid/1", run_id, run_id))
    conn.commit()


def test_a_rebuilt_digest_through_dispatch_keeps_a_second_row(setup):
    cfg, conn = setup
    run_id = _run(conn)
    _store_a_posting(conn, run_id)
    dispatch.dispatch(conn, cfg, _report(run_id))
    report = rebuild.report_for(conn, cfg, run_id)
    assert report["rebuilt"] is True
    outcome = dispatch.dispatch(conn, cfg, report)
    assert outcome.action == "queued"
    assert [(r["run_id"], r["action"], r["rebuilt"]) for r in _rows(cfg)] == [
        (run_id, "queued", 0), (run_id, "queued", 1)]


# ------------------------------------- a failing insert stops no delivery

def test_an_insert_that_raises_leaves_the_digest_queued(setup):
    cfg, conn = setup
    run_id = _run(conn)
    _refuse(conn, "INSERT")
    outcome = dispatch.dispatch(conn, cfg, _report(run_id))
    assert outcome.action == "queued"
    assert outcome.detail.startswith("digest queued for the host transport: ")
    assert outcome.detail.endswith(" The text could not be kept.")
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [run_id]
    assert _rows(cfg) == []
    # The failed write holds no transaction open: a write lock left behind would stall
    # the next writer, such as the progress notes of a run started from the interface.
    assert conn.in_transaction is False


def test_an_insert_that_raises_on_the_smtp_path_still_records_the_send(setup,
                                                                       monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)
    send = FakeSend()
    _smtp(cfg, monkeypatch, send)
    _refuse(conn, "INSERT")
    outcome = dispatch.dispatch(conn, cfg, _report(run_id))
    assert outcome.action == "sent"
    assert outcome.detail == ("sent to 1 recipient(s) via smtp.example.invalid:587"
                              " The text could not be kept.")
    assert len(send.calls) == 1
    assert _digest_sent(cfg, run_id) == 1
    assert _rows(cfg) == []


def test_a_send_that_raises_keeps_no_row_and_propagates(setup, monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)

    def broken(subject, body, settings):
        raise ConnectionRefusedError("smtp.example.invalid refused (test)")

    _smtp(cfg, monkeypatch, broken)
    with pytest.raises(ConnectionRefusedError):
        dispatch.dispatch(conn, cfg, _report(run_id))
    assert _rows(cfg) == []
    assert _digest_sent(cfg, run_id) == 0
    assert outbox.pending(cfg.db_path) == []


# ------------------------------------------------- the text, byte for byte

def test_the_kept_subject_and_body_are_the_composed_ones(setup):
    cfg, conn = setup
    run_id = _run(conn)
    _store_a_posting(conn, run_id)
    outcome = dispatch.dispatch(conn, cfg, rebuild.report_for(conn, cfg, run_id))
    row = _rows(cfg)[0]
    assert row["subject"] == outcome.subject
    assert row["body"] == outcome.body
    assert row["subject"] != row["body"]
    queued = outbox.pending(cfg.db_path)[0]
    assert (row["subject"], row["body"]) == (queued.subject, queued.body)


# --------------------------------------- sent_at, and which row is stamped

def test_outbox_sent_stamps_the_latest_queued_text_of_that_run_only(setup, capsys):
    cfg, conn = setup
    run_n, run_m = _run(conn), _run(conn)
    dispatch.dispatch(conn, cfg, _report(run_n))                 # queued, older
    dispatch.dispatch(conn, cfg, _report(run_n))                 # queued, latest of N
    dispatch.dispatch(conn, cfg, _report(run_m))                 # queued, another run
    dispatch.dispatch(conn, cfg, _report(run_n, seeding=True))   # skipped, latest of N
    assert [(r["run_id"], r["action"]) for r in _rows(cfg)] == [
        (run_n, "queued"), (run_n, "queued"), (run_m, "queued"), (run_n, "skipped")]
    capsys.readouterr()
    assert _cli(cfg, "outbox", "--sent", str(run_n)) == 0
    out, err = capsys.readouterr()
    assert out == f"run {run_n} recorded as delivered\n"
    assert err == ""
    stamped = [r["sent_at"] is not None for r in _rows(cfg)]
    assert stamped == [False, True, False, False]
    assert _stamp(_rows(cfg)[1]["sent_at"])
    assert _digest_sent(cfg, run_n) == 1
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [run_m]


def test_outbox_sent_never_stamps_a_sent_text(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    queued = _keep(conn, run_id, "queued", "queued subject", "queued body")
    sent = _keep(conn, run_id, "sent", "sent subject", "sent body")   # higher id
    assert sent > queued
    capsys.readouterr()
    assert _cli(cfg, "outbox", "--sent", str(run_id)) == 0
    capsys.readouterr()
    stamps = {r["id"]: r["sent_at"] for r in _rows(cfg)}
    assert stamps[queued] is not None
    assert stamps[sent] is None


def test_outbox_sent_stamps_an_unsendable_text(setup, monkeypatch, capsys):
    cfg, conn = setup
    run_id = _run(conn)

    def not_configured(subject, body, settings):
        raise mail.MailNotConfigured("missing: host")

    _smtp(cfg, monkeypatch, not_configured)
    assert dispatch.dispatch(conn, cfg, _report(run_id)).action == "unsendable"
    assert [r["sent_at"] for r in _rows(cfg)] == [None]
    capsys.readouterr()
    assert _cli(cfg, "outbox", "--sent", str(run_id)) == 0
    capsys.readouterr()
    rows = _rows(cfg)
    assert [r["action"] for r in rows] == ["unsendable"]
    assert rows[0]["sent_at"] is not None and _stamp(rows[0]["sent_at"])
    assert _digest_sent(cfg, run_id) == 1


def test_outbox_sent_with_no_kept_text_still_records_the_delivery(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    outbox.write(cfg.db_path, run_id, "Vedetta - a subject", "a body")
    capsys.readouterr()
    assert _cli(cfg, "outbox", "--sent", str(run_id)) == 0
    out, err = capsys.readouterr()
    assert out == f"run {run_id} recorded as delivered\n"
    assert err == ""
    assert _digest_sent(cfg, run_id) == 1
    assert outbox.pending(cfg.db_path) == []
    assert _rows(cfg) == []


# ---------------------------------- a failing sent_at write changes no delivery

def test_outbox_sent_with_the_stamp_failing_still_records_the_delivery(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    dispatch.dispatch(conn, cfg, _report(run_id))
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [run_id]
    _refuse(conn, "UPDATE", temp=False)   # in the file: the command opens its own
    capsys.readouterr()
    assert _cli(cfg, "outbox", "--sent", str(run_id)) == 0
    out, err = capsys.readouterr()
    assert out == f"run {run_id} recorded as delivered\n"
    assert err == "the delivery time could not be kept: refused by the test\n"
    assert outbox.pending(cfg.db_path) == []
    assert _digest_sent(cfg, run_id) == 1
    assert [r["sent_at"] for r in _rows(cfg)] == [None]


def test_an_smtp_send_with_the_stamp_failing_is_still_sent(setup, monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)
    send = FakeSend()
    _smtp(cfg, monkeypatch, send)
    _refuse(conn, "UPDATE")
    outcome = dispatch.dispatch(conn, cfg, _report(run_id))
    assert outcome.action == "sent"
    assert outcome.detail == ("sent to 1 recipient(s) via smtp.example.invalid:587"
                              " The delivery time could not be kept.")
    assert len(send.calls) == 1
    assert _digest_sent(cfg, run_id) == 1
    assert [(r["action"], r["sent_at"]) for r in _rows(cfg)] == [("sent", None)]


# ------------------------- a COMMIT that fails, after a statement that succeeded

class _CommitFails:
    """The connection `dispatch` is given, except that its commit raises when the last
    statement began with `prefix`: the statement itself succeeds, only its commit fails."""

    def __init__(self, conn, prefix: str):
        self._conn, self._prefix, self._last = conn, prefix, ""

    def execute(self, sql, *args):
        self._last = sql
        return self._conn.execute(sql, *args)

    def commit(self):
        if self._last.startswith(self._prefix):
            raise sqlite3.OperationalError("disk I/O error (test)")
        self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_commit_of_the_kept_row_that_fails_leaves_the_digest_queued(setup):
    """The INSERT succeeds and the COMMIT fails: a deferred foreign key to a run that
    does not exist is checked only at commit."""
    cfg, conn = setup
    missing = 9999
    conn.execute("PRAGMA defer_foreign_keys=ON")
    outcome = dispatch.dispatch(conn, cfg, _report(missing))
    assert outcome.action == "queued"
    assert outcome.detail.startswith("digest queued for the host transport: ")
    assert outcome.detail.endswith(" The text could not be kept.")
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [missing]
    assert _rows(cfg) == []
    assert conn.in_transaction is False


def test_a_commit_of_the_kept_row_that_fails_on_smtp_still_records_the_send(
        setup, monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)
    send = FakeSend()
    _smtp(cfg, monkeypatch, send)
    proxy = _CommitFails(conn, "INSERT INTO digest_text")
    outcome = dispatch.dispatch(proxy, cfg, _report(run_id))
    assert outcome.action == "sent"
    assert outcome.detail == ("sent to 1 recipient(s) via smtp.example.invalid:587"
                              " The text could not be kept.")
    assert len(send.calls) == 1
    assert _digest_sent(cfg, run_id) == 1
    assert _rows(cfg) == []
    assert conn.in_transaction is False


def test_a_commit_of_the_smtp_delivery_time_that_fails_is_still_sent(setup,
                                                                   monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)
    send = FakeSend()
    _smtp(cfg, monkeypatch, send)
    proxy = _CommitFails(conn, "UPDATE digest_text")
    outcome = dispatch.dispatch(proxy, cfg, _report(run_id))
    assert outcome.action == "sent"
    assert outcome.detail == ("sent to 1 recipient(s) via smtp.example.invalid:587"
                              " The delivery time could not be kept.")
    assert len(send.calls) == 1
    assert _digest_sent(cfg, run_id) == 1
    assert [(r["action"], r["sent_at"]) for r in _rows(cfg)] == [("sent", None)]
    assert conn.in_transaction is False


def test_outbox_sent_whose_second_connection_fails_still_records_the_delivery(
        setup, monkeypatch, capsys):
    """The stamp opens a connection of its own; if that open fails, the delivery is
    still recorded and the queued file removed, and the command exits 0, or the
    runner would mail the digest again."""
    cfg, conn = setup
    run_id = _run(conn)
    dispatch.dispatch(conn, cfg, _report(run_id))
    assert [p.run_id for p in outbox.pending(cfg.db_path)] == [run_id]
    real = db_mod.connect
    calls = []

    def second_fails(path):
        calls.append(path)
        if len(calls) == 2:
            raise sqlite3.OperationalError("unable to open database file")
        return real(path)

    monkeypatch.setattr(db_mod, "connect", second_fails)
    capsys.readouterr()
    assert _cli(cfg, "outbox", "--sent", str(run_id)) == 0
    out, err = capsys.readouterr()
    assert len(calls) == 2
    assert out == f"run {run_id} recorded as delivered\n"
    assert err.startswith("the delivery time could not be kept:")
    assert err == "the delivery time could not be kept: unable to open database file\n"
    assert outbox.pending(cfg.db_path) == []
    assert _digest_sent(cfg, run_id) == 1
    assert [r["sent_at"] for r in _rows(cfg)] == [None]


# ------------------------------------- no row before the delivery step

def test_an_outbox_write_that_raises_keeps_no_row(setup, monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)

    def full(*args):
        raise OSError("no space left on the device (test)")

    monkeypatch.setattr(outbox, "write", full)
    with pytest.raises(OSError):
        dispatch.dispatch(conn, cfg, _report(run_id))
    assert _rows(cfg) == []


def test_an_unsendable_digest_whose_outbox_write_raises_keeps_no_row(setup,
                                                                     monkeypatch):
    cfg, conn = setup
    run_id = _run(conn)

    def not_configured(subject, body, settings):
        raise mail.MailNotConfigured("missing: host")

    def full(*args):
        raise OSError("no space left on the device (test)")

    _smtp(cfg, monkeypatch, not_configured)
    monkeypatch.setattr(outbox, "write", full)
    with pytest.raises(OSError):
        dispatch.dispatch(conn, cfg, _report(run_id))
    assert _rows(cfg) == []


# ---------------------------------------------------------------- --as-sent

def _keep(conn, run_id, action, subject, body):
    return dispatch.keep_text(conn, run_id, action, False, subject, body)


def _composed(cfg, row_id) -> str:
    return next(r["composed_at"] for r in _rows(cfg) if r["id"] == row_id)


def test_as_sent_prints_the_latest_text_that_was_not_skipped(setup, capsys):
    cfg, conn = setup
    run_n, run_m = _run(conn), _run(conn)
    _keep(conn, run_n, "queued", "subject one", "body one")
    latest = _keep(conn, run_n, "queued", "subject two", "body two\nline two")
    _keep(conn, run_m, "queued", "other subject", "other body")
    _keep(conn, run_m, "queued", "other subject", "other body")
    _keep(conn, run_n, "skipped", "subject skipped", "body skipped")
    capsys.readouterr()
    assert _cli(cfg, "digest", "--run", str(run_n), "--as-sent") == 0
    out, err = capsys.readouterr()
    # The layout of `digest --run N --stdout`: subject, a blank line, the body.
    assert out == "subject two\n\nbody two\nline two\n"
    assert err == (f"kept text for run {run_n}: queued, composed "
                   f"{_composed(cfg, latest)}, no delivery recorded; "
                   f"3 text(s) kept for this run\n")


def test_as_sent_falls_back_to_a_skipped_text(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    _keep(conn, run_id, "skipped", "subject skipped", "body skipped")
    capsys.readouterr()
    assert _cli(cfg, "digest", "--run", str(run_id), "--as-sent") == 0
    out, err = capsys.readouterr()
    assert out == "subject skipped\n\nbody skipped\n"
    assert err.startswith(f"kept text for run {run_id}: skipped, composed ")
    assert err.endswith(", no delivery recorded; 1 text(s) kept for this run\n")


def test_as_sent_says_when_the_text_was_delivered(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    row_id = _keep(conn, run_id, "queued", "a subject", "a body")
    assert dispatch.stamp_delivered(conn, run_id) == row_id
    sent_at = _rows(cfg)[0]["sent_at"]
    capsys.readouterr()
    assert _cli(cfg, "digest", "--run", str(run_id), "--as-sent") == 0
    err = capsys.readouterr().err
    assert err == (f"kept text for run {run_id}: queued, composed "
                   f"{_composed(cfg, row_id)}, delivered {sent_at}; "
                   f"1 text(s) kept for this run\n")


def test_as_sent_with_no_kept_text_says_so_and_fails(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    capsys.readouterr()
    assert _cli(cfg, "digest", "--run", str(run_id), "--as-sent") == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == f"no digest text is kept for run {run_id}\n"


def _state(cfg) -> tuple:
    fresh = sqlite3.connect(str(cfg.db_path))
    try:
        dump = list(fresh.iterdump())
    finally:
        fresh.close()
    folder = outbox.directory(cfg.db_path)
    files = sorted(os.listdir(folder)) if folder.is_dir() else []
    return dump, files


def test_as_sent_reads_only(setup, capsys):
    """A run a rebuild would queue a digest for: `--as-sent` must not."""
    cfg, conn = setup
    run_id = _run(conn)
    _store_a_posting(conn, run_id)
    _keep(conn, run_id, "queued", "a subject", "a body")
    before = _state(cfg)
    capsys.readouterr()
    assert _cli(cfg, "digest", "--run", str(run_id), "--as-sent") == 0
    assert capsys.readouterr().out == "a subject\n\na body\n"
    assert _state(cfg) == before
    assert outbox.pending(cfg.db_path) == []
    assert len(_rows(cfg)) == 1


def test_as_sent_cannot_be_combined_with_stdout(setup, capsys):
    cfg, conn = setup
    run_id = _run(conn)
    _store_a_posting(conn, run_id)
    _keep(conn, run_id, "queued", "a subject", "a body")
    before = _state(cfg)
    capsys.readouterr()
    assert _cli(cfg, "digest", "--run", str(run_id), "--as-sent", "--stdout") == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("refused: --as-sent")
    assert _state(cfg) == before


# ------------------------------------------------------------- the run page

def _client(tmp_path, monkeypatch, offline_config):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)
    application = app_module.create_app()
    application.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
    return application.test_client()


def _page(client, run_id) -> str:
    response = client.get(f"/runs/{run_id}")
    assert response.status_code == 200
    return response.data.decode("utf-8")


def test_the_run_page_shows_the_kept_text_only_when_there_is_one(setup, tmp_path,
                                                                  monkeypatch,
                                                                  offline_config):
    cfg, conn = setup
    bare, kept = _run(conn), _run(conn)
    _keep(conn, kept, "queued", "Vedetta - the subject", "the body that was queued")
    _keep(conn, kept, "skipped", "Vedetta - skipped", "the body that was skipped")
    client = _client(tmp_path, monkeypatch, offline_config)
    assert "The digest as composed" not in _page(client, bare)
    page = _page(client, kept)
    assert "<summary>The digest as composed</summary>" in page
    assert "queued, composed " in page
    assert "no delivery recorded; 2 texts kept for this run" in page
    assert "<pre>Vedetta - the subject\n\nthe body that was queued</pre>" in page
    assert "the body that was skipped" not in page


def test_the_run_page_shows_the_delivery_time(setup, tmp_path, monkeypatch,
                                              offline_config):
    cfg, conn = setup
    run_id = _run(conn)
    row_id = _keep(conn, run_id, "queued", "Vedetta - the subject", "the body")
    dispatch.stamp_sent(conn, row_id)
    sent_at = _rows(cfg)[0]["sent_at"]
    assert sent_at is not None
    client = _client(tmp_path, monkeypatch, offline_config)
    page = _page(client, run_id)
    assert f"delivered {sent_at}; 1 text kept for this run" in page
    assert "no delivery recorded" not in page


def test_the_run_page_escapes_the_kept_text(setup, tmp_path, monkeypatch,
                                            offline_config):
    cfg, conn = setup
    run_id = _run(conn)
    _keep(conn, run_id, "queued", "a <b>subject</b>", "<script>alert(1)</script>")
    client = _client(tmp_path, monkeypatch, offline_config)
    page = _page(client, run_id)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)" not in page
    assert "a &lt;b&gt;subject&lt;/b&gt;" in page


# ------------------------------------------------------------------- the banner

BANNER = [
    "The NOT WATCHED list is not rebuilt: it describes today, not that run.",
    "The closed count is not rebuilt either: it is reported as zero.",
    "A rebuilt digest carries no list of sources still polled but",
    "absent from the watchlist file.",
]


def test_a_rebuilt_digest_says_what_it_does_not_carry(setup):
    cfg, _ = setup
    lines = render.render_text(_report(4, rebuilt=True), cfg).splitlines()
    start = lines.index(BANNER[0])
    assert lines[start:start + 4] == BANNER


def test_a_live_digest_carries_no_rebuilt_banner(setup):
    cfg, _ = setup
    body = render.render_text(_report(4), cfg)
    for line in BANNER:
        assert line not in body


# ------------------------------------- nothing is pending when dispatch is reached

def _record_entry(monkeypatch, seen):
    real = dispatch.dispatch

    def recording(conn, config, report):
        seen.append(conn.in_transaction)
        return real(conn, config, report)

    monkeypatch.setattr(dispatch, "dispatch", recording)


def test_every_caller_reaches_dispatch_with_nothing_uncommitted(setup, tmp_path,
                                                               monkeypatch,
                                                               offline_config):
    """A failed write of the kept text is rolled back (`dispatch._keep`). That discards
    only the failed row because no caller has anything uncommitted on the connection
    when it calls `dispatch`: the command-line run, `vedetta digest --run N`, and the
    run started from the interface."""
    cfg, conn = setup
    config_mod.sync_watchlist(conn, cfg.watchlist)
    seen: list[bool] = []
    _record_entry(monkeypatch, seen)
    assert _cli(cfg, "run") == 0
    run_id = conn.execute("SELECT max(id) FROM run").fetchone()[0]
    assert _cli(cfg, "digest", "--run", str(run_id)) == 0
    assert seen == [False, False]

    # Still recording: the interface calls `dispatch` through the module attribute.
    client = _client(tmp_path, monkeypatch, offline_config)
    location = form_token.post(client, "/run").headers["Location"]
    web_run = int(location.rstrip("/").split("/")[-1])
    deadline = time.time() + 30
    while time.time() < deadline:
        state = conn.execute("SELECT state FROM run WHERE id = ?", (web_run,)).fetchone()
        if state and state[0] != "running":
            break
        time.sleep(0.1)
    assert seen == [False, False, False]
    assert [r["action"] for r in _rows(cfg)] == ["queued", "queued", "queued"]
