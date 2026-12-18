"""`vedetta/api/core.py`: the read-only open, the envelope and the error codes
(docs/agent-interface.md, sections 3, 4 and 8).

The open-watcher is skipped on no platform: it intercepts every open, so it fails
wherever a plain open happens, not only where the dropped locks would show. Only the
test of a path with `?` in it is skipped on Windows, which forbids that character,
and the test of a symbolic link wherever one cannot be created."""
from __future__ import annotations

import builtins
import io
import os
import re
import sqlite3

import pytest

from vedetta import db as db_mod
from vedetta.api import core, reads

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTRACT = os.path.join(ROOT, "docs", "agent-interface.md")


def _db(tmp_path):
    """A real database, made the way the application makes it."""
    path = tmp_path / "v.db"
    db_mod.connect(path).close()
    return path


def _tree(directory):
    return sorted(os.path.relpath(os.path.join(d, n), directory)
                  for d, dirs, files in os.walk(directory) for n in dirs + files)


# --- a missing database: database_missing, and nothing created ---


@pytest.mark.parametrize("parent_exists", [True, False])
def test_a_missing_database_is_database_missing_and_nothing_is_created(
        tmp_path, parent_exists):
    runtime = tmp_path / "runtime"
    if parent_exists:
        runtime.mkdir()
    path = runtime / "vedetta.db"
    before = _tree(tmp_path)
    code = None
    try:
        core.open_ro(path).close()
    except core.ApiError as exc:
        code = exc.code
    # First what is on disk, so a creating open fails here, by name.
    assert _tree(tmp_path) == before, "open_ro created something"
    assert not path.exists() and runtime.exists() == parent_exists
    assert code == "database_missing"


# --- a file that is not a database: database_unreadable ---


def test_a_file_that_is_not_a_database_is_database_unreadable(tmp_path):
    path = tmp_path / "v.db"
    content = b"this is not a database\n" * 200
    path.write_bytes(content)
    with pytest.raises(core.ApiError) as raised:
        core.open_ro(path)
    assert raised.value.code == "database_unreadable"
    assert "not a database" in raised.value.detail
    assert path.read_bytes() == content
    assert sorted(os.listdir(tmp_path)) == ["v.db"]


# --- nothing but SQLite opens the file, and only with mode=ro ---


def _opens_on(monkeypatch, db):
    """Every SQLite connection, with its arguments, and every plain open of the
    database file or its `-wal`/`-shm`, made from here on. Built like the watcher of
    `tests/test_health.py`."""
    seen = []
    target = os.path.normcase(os.path.abspath(db))

    def watch(kind, real):
        def wrapper(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)):
                name = os.path.normcase(os.path.abspath(os.fspath(file)))
                if name.startswith(target):
                    seen.append((kind, name))
            return real(file, *args, **kwargs)
        return wrapper

    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        seen.append(("sqlite3.connect", args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(builtins, "open", watch("open", builtins.open))
    monkeypatch.setattr(io, "open", watch("io.open", io.open))
    monkeypatch.setattr(os, "open", watch("os.open", os.open))
    return seen


def test_only_sqlite_opens_the_database_and_only_with_mode_ro(tmp_path, monkeypatch):
    db = _db(tmp_path)
    seen = _opens_on(monkeypatch, db)
    conn = core.open_ro(db)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        conn.close()
    plain = [s for s in seen if s[0] != "sqlite3.connect"]
    assert plain == [], f"a plain open of the database: {plain}"
    connects = [s for s in seen if s[0] == "sqlite3.connect"]
    assert len(connects) == 1, connects
    _, args, kwargs = connects[0]
    uri = args[0] if args else kwargs.get("database")
    assert kwargs.get("uri") is True and uri.startswith("file:"), (args, kwargs)
    assert "mode=ro" in uri.partition("?")[2].split("&"), f"not opened mode=ro: {uri}"


@pytest.mark.skipif(os.name == "nt", reason="Windows forbids `?` in a file name")
def test_a_path_with_uri_characters_opens_the_right_file_and_creates_nothing(tmp_path):
    """A space, `?`, `#` and `%` in the directory: a bare `file:{path}` URI would cut
    the path at `?`, lose `mode=ro` after `#`, and open (creating) another file."""
    folder = tmp_path / "a b?c#d%41"
    folder.mkdir()
    path = folder / "v.db"
    plain = sqlite3.connect(path)
    plain.execute("CREATE TABLE marker (v TEXT)")
    plain.execute("INSERT INTO marker VALUES ('the right file')")
    plain.commit()
    plain.close()
    before = _tree(tmp_path)

    conn = core.open_ro(path)
    try:
        marker = conn.execute("SELECT v FROM marker").fetchone()[0]
    finally:
        conn.close()
    assert marker == "the right file"
    beside = {os.path.relpath(f"{path}{s}", tmp_path) for s in ("-wal", "-shm")}
    assert set(_tree(tmp_path)) - beside == set(before), "open_ro created something"
    assert set(before) <= set(_tree(tmp_path))


def _tables(path, count):
    plain = sqlite3.connect(path)
    for n in range(count):
        plain.execute(f"CREATE TABLE t{n} (x INTEGER)")
    plain.commit()
    plain.close()


def test_a_path_with_dotdot_after_a_symbolic_link_opens_the_file_the_system_reaches(
        tmp_path):
    """`a/link/../v.db` with `a/link` pointing to `b/c`: the system reaches `b/v.db`.
    Folding `..` by the text of the path would open the decoy `a/v.db` instead."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b" / "c").mkdir(parents=True)
    true_db, decoy = tmp_path / "b" / "v.db", tmp_path / "a" / "v.db"
    _tables(true_db, 2)
    _tables(decoy, 5)
    try:
        os.symlink(tmp_path / "b" / "c", tmp_path / "a" / "link",
                   target_is_directory=True)
    except OSError:
        pytest.skip("a symbolic link cannot be created here")
    path = tmp_path / "a" / "link" / ".." / "v.db"
    reached = os.stat(path)
    counts = {true_db: 2, decoy: 5}
    expected = [counts[c] for c in counts
                if (os.stat(c).st_ino, os.stat(c).st_dev)
                == (reached.st_ino, reached.st_dev)]
    assert len(expected) == 1, "the system reaches neither candidate"
    if os.name != "nt":
        assert expected == [2], "the system does not reach the true file"
    before = _tree(tmp_path)

    conn = core.open_ro(path)
    try:
        objects = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
    finally:
        conn.close()
    assert objects == expected[0], f"opened a file with {objects} tables"
    assert reads.check(path)["objects"] == expected[0]

    beside = {os.path.relpath(f"{f}{s}", tmp_path)
              for f in (true_db, decoy) for s in ("-wal", "-shm")}
    assert set(_tree(tmp_path)) - beside == set(before), "open_ro created something"
    assert set(before) <= set(_tree(tmp_path))


# --- a write through the connection fails ---


def test_an_insert_through_the_connection_fails_and_changes_nothing(tmp_path):
    path = tmp_path / "w.db"
    plain = sqlite3.connect(path)
    plain.execute("CREATE TABLE t (x INTEGER)")
    plain.commit()
    plain.close()

    conn = core.open_ro(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly|read-only|query_only"):
            conn.execute("INSERT INTO t (x) VALUES (1)")
            conn.commit()
    finally:
        conn.close()
    check = sqlite3.connect(path)
    assert check.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    check.close()


def test_the_connection_sets_query_only(tmp_path):
    """The second barrier on its own: with `mode=ro` alone, this goes red."""
    conn = core.open_ro(_db(tmp_path))
    try:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    finally:
        conn.close()


# --- the code holds what the contract holds, and no more ---


def _section(text, number):
    start = text.index(f"\n## {number}. ")
    end = text.index(f"\n## {number + 1}. ", start)
    return text[start:end]


def _contract():
    with builtins.open(CONTRACT, encoding="utf-8") as handle:
        return handle.read()


def test_the_error_codes_exits_and_retries_are_the_contracts():
    """Section 4's table, cell by cell: a code, an exit or a retry the contract does
    not fill is absent from the code too."""
    rows = re.findall(r"^\| `([a-z_]+)` \|[^|]*\|([^|]*)\|([^|]*)\|$",
                      _section(_contract(), 4), re.MULTILINE)
    assert tuple(code for code, _, _ in rows) == core.ERROR_CODES
    exits = {code: int(e) for code, e, _ in rows if e.strip()}
    retries = {code: r.strip().strip("`") for code, _, r in rows if r.strip()}
    assert exits == core.EXIT_FOR_CODE
    assert retries == core.RETRY_FOR_CODE
    values = re.search(r"`retry` is one of (.+?)\.\n", _section(_contract(), 4)).group(1)
    assert tuple(re.findall(r"`([a-z_]+)`", values)) == core.RETRY_VALUES


def test_the_envelope_has_the_contracts_keys_in_order():
    keys = re.findall(r"^\| `([a-z_]+)` \|", _section(_contract(), 3), re.MULTILINE)
    assert tuple(keys) == core.ENVELOPE_KEYS
    answer = core.envelope(verb="runs", caller="agent-a", target={"kind": "prod"},
                           seq=7, elapsed_ms=12, at="2026-12-15T00:00:00Z",
                           gate_version="g", image_id="sha256:0", data={"runs": []})
    assert tuple(answer) == core.ENVELOPE_KEYS
    assert (answer["api"], answer["ok"], answer["error"], answer["contract"],
            answer["truncated"]) == (1, True, None, True, False)


def test_an_error_envelope_is_not_ok_and_carries_the_error():
    error = core.ApiError("run_in_progress", "a run holds the lock", detail="cli:cron")
    answer = core.envelope(verb="runs", caller="agent-a", target={"kind": "prod"},
                           seq=8, elapsed_ms=1, at="2026-12-15T00:00:00Z",
                           gate_version="g", image_id="sha256:0", error=error)
    assert answer["ok"] is False
    assert answer["error"] == {"code": "run_in_progress", "message": "a run holds the lock",
                               "detail": "cli:cron", "retry": "after_lock"}
    assert core.exit_status("run_in_progress") == 3


def test_a_code_outside_the_list_is_refused():
    with pytest.raises(ValueError):
        core.ApiError("database_gone", "no")
    with pytest.raises(ValueError):
        core.exit_status("database_gone")
    with pytest.raises(TypeError):      # a retry comes from the contract, never a caller
        core.ApiError("database_missing", "no", retry="never")


def test_what_the_contract_leaves_open_is_refused_not_guessed():
    """`forbidden` has no exit status and no retry in section 4: section 12, item 4.
    Building its answer or its exit must fail until the contract says."""
    rows = re.findall(r"^\| `forbidden` \|[^|]*\|([^|]*)\|([^|]*)\|$",
                      _section(_contract(), 4), re.MULTILINE)
    assert rows == [(" ", " ")], "the code this test uses is no longer open: pick another"
    error = core.ApiError("forbidden", "no such thing")
    assert error.retry is None
    with pytest.raises(core.NotFixed):
        error.as_dict()
    with pytest.raises(core.NotFixed):
        core.exit_status("forbidden")
    assert core.exit_status(None) == 0
    assert core.exit_status("unsupported_version") == 2
