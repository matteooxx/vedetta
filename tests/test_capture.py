"""The capture seam: `run --record` writes what a poll said, `replay` runs the current
adapter on it with no network (`vedetta/adapters/capture.py`).

Everything here is offline. The board is invented and its host is `.invalid`; the
recording transport is given a `MockTransport` in place of the real one, and replay
has no transport but the recording.

These also settle two things the plan took on trust: that `httpx.Client` accepts a
custom `transport=` as assumed, and that an exception raised inside a custom transport
reaches the adapter unwrapped (`ReplayMiss` below would be swallowed otherwise).
"""
from __future__ import annotations

import gzip
import json
import shutil
import subprocess
import time
from types import SimpleNamespace
from pathlib import Path

import httpx
import pytest

from vedetta import cli as cli_mod
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import capture
from vedetta.adapters import workday as workday_mod
from vedetta.adapters.base import USER_AGENT, Adapter, AdapterError
from vedetta.adapters.workday import WorkdayAdapter

ROOT = Path(__file__).resolve().parent.parent

HOST = "https://bottega.invalid"
ENDPOINT = f"{HOST}/wday/cxs/bottega/Careers/jobs"
DETAIL_PATH = "/job/Nowhere/Cellar-Keeper_R-1"
DETAIL_URL = f"{HOST}/wday/cxs/bottega/Careers{DETAIL_PATH}"


def _board() -> list[dict]:
    """25 entries: two listing pages (20 + 5). Only the first has an advert to read,
    so the whole poll is two POSTs that differ only in their body, and one GET."""
    entries = [{"title": "Cellar Keeper", "externalPath": DETAIL_PATH,
                "locationsText": "2 Locations", "postedOn": "Posted 3 Days Ago"}]
    for i in range(1, 25):
        entries.append({"title": f"Taster {i}", "bulletFields": [f"R-{100 + i}"],
                        "locationsText": "Nowhere", "postedOn": "Posted Today"})
    return entries


def _tenant(request: httpx.Request) -> httpx.Response:
    """The invented tenant: POST pages the listing, GET is the one advert."""
    board = _board()
    if request.method == "POST" and str(request.url) == ENDPOINT:
        body = json.loads(request.content)
        page = board[body["offset"]: body["offset"] + body["limit"]]
        return httpx.Response(200, json={"jobPostings": page,
                                         "total": len(board) if body["offset"] == 0
                                         else 0})
    if request.method == "GET" and str(request.url) == DETAIL_URL:
        # Compressed on purpose: the recording must keep the bytes as they came
        # off the wire, and the replay must have the client decode them again.
        advert = json.dumps({"jobPostingInfo": {
            "jobDescription": "<p>Keeps the cellar at a steady temperature.</p>",
            "location": "Nowhere North",
            "additionalLocations": ["Nowhere South"]}}).encode()
        return httpx.Response(200, headers={"Content-Encoding": "gzip",
                                            "Content-Type": "application/json"},
                              content=gzip.compress(advert))
    return httpx.Response(404)


def _record(tmp_path, offline_config, monkeypatch,
            tenant=_tenant) -> tuple[Path, dict]:
    """One real `execute_in` over the invented board, recorded. Returns the capture
    directory and the capture document."""
    monkeypatch.setattr(workday_mod, "POLITE_DELAY", 0)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (70, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "enabled, verified_on) VALUES (70, 70, 'workday', 'bottega', ?, 1, "
                 "'2026-01-01')", (ENDPOINT,))
    conn.commit()

    directory = tmp_path / "captures"
    recorder = capture.Recorder(directory, inner=httpx.MockTransport(tenant))
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    report = run_mod.execute_in(conn, cfg, run_id, recorder=recorder)
    conn.close()

    poll = report["polls"][0]
    assert poll["outcome"] == "ok" and poll["count"] == 25, poll
    assert len(recorder.written) == 1, recorder.written
    path = recorder.written[0]
    assert path.name.endswith(capture.CAPTURE_SUFFIX)
    return directory, json.loads(path.read_text(encoding="utf-8"))


# --- 1. round trip -----------------------------------------------------------------


def test_a_recorded_workday_poll_replays_to_identical_items(tmp_path, offline_config,
                                                            monkeypatch):
    directory, document = _record(tmp_path, offline_config, monkeypatch)

    exchanges = document["exchanges"]
    assert [(e["method"], e["url"]) for e in exchanges] == [
        ("POST", ENDPOINT), ("POST", ENDPOINT), ("GET", DETAIL_URL)], exchanges
    assert exchanges[0]["request_body_sha256"] != exchanges[1]["request_body_sha256"]
    stored = document["result"]
    assert len(stored["items"]) == 25 and stored["error"] is None
    cellar = stored["items"][0]
    assert cellar["key"] == DETAIL_PATH
    assert "steady temperature" in cellar["text"], cellar
    assert cellar["location"] == "Nowhere North; Nowhere South", cellar

    outcomes = capture.replay(directory)
    assert [(o.status, o.details) for o in outcomes] == [("identical", [])], outcomes

    # The two listing POSTs go to one URL and differ only in their body. Asked in
    # the opposite order, each must still get its own page: the body is part of the
    # key, not a detail the recorded order happens to cover.
    transport = capture.ReplayTransport(exchanges)
    with httpx.Client(transport=transport) as client:
        second = client.post(ENDPOINT, json={"limit": 20, "offset": 20,
                                             "searchText": "", "appliedFacets": {}},
                             headers={"Content-Type": "application/json"})
        first = client.post(ENDPOINT, json={"limit": 20, "offset": 0,
                                            "searchText": "", "appliedFacets": {}},
                            headers={"Content-Type": "application/json"})
    assert len(second.json()["jobPostings"]) == 5, (
        "the request for offset 20 was served the page recorded for offset 0: "
        "replay is not telling requests apart by their body")
    assert len(first.json()["jobPostings"]) == 20


# --- 2. a request never recorded ---------------------------------------------------


def test_a_request_never_recorded_is_not_replayable_and_returns_no_items(
        tmp_path, offline_config, monkeypatch):
    _, document = _record(tmp_path, offline_config, monkeypatch)
    # The advert's GET removed: the Workday detail fetch is exactly the place that
    # swallows httpx errors and AdapterError, so a miss of either type would come
    # back as a posting without its advert - a quiet success.
    document["exchanges"] = [e for e in document["exchanges"] if e["method"] != "GET"]
    pruned = tmp_path / "pruned"
    pruned.mkdir()
    (pruned / f"pruned{capture.CAPTURE_SUFFIX}").write_text(
        json.dumps(document), encoding="utf-8")

    outcomes = capture.replay(pruned)
    assert len(outcomes) == 1
    assert outcomes[0].status == "not replayable", (outcomes[0].status,
                                                    outcomes[0].details)
    assert any(f"GET {DETAIL_URL}" in line for line in outcomes[0].details), outcomes

    adapter = WorkdayAdapter()
    adapter.transport = capture.ReplayTransport(document["exchanges"])
    items = "never assigned"
    with pytest.raises(capture.ReplayMiss):
        items = adapter.fetch(document["source"],
                              known_keys=set(document["known_keys"]),
                              detail_budget=document["detail_budget"])
    assert items == "never assigned"
    assert not issubclass(capture.ReplayMiss, (httpx.HTTPError, AdapterError))


# --- 3. the hook leaves today's construction alone ---------------------------------


def test_with_transport_unset_the_client_is_built_exactly_as_before(monkeypatch):
    calls = []

    def fake_client(*args, **kwargs):
        calls.append((args, kwargs))
        return "built"

    monkeypatch.setattr(httpx, "Client", fake_client)
    adapter = Adapter()
    adapter.identify({})
    assert adapter.transport is None
    assert adapter.client() == "built"
    assert calls == [((), {
        "headers": {"User-Agent": USER_AGENT, "Accept": "application/json"},
        "follow_redirects": True,
        "timeout": 25.0,
    })], calls

    marker = httpx.MockTransport(lambda request: httpx.Response(204))
    adapter.transport = marker
    adapter.client()
    assert calls[1][1].get("transport") is marker, calls[1]


# --- 4. --record refuses the project root ------------------------------------------


def test_record_inside_the_project_root_is_refused(tmp_path, monkeypatch, capsys):
    def went_ahead(args):
        raise AssertionError("the run went ahead: --record inside the project root "
                             "was not refused")

    monkeypatch.setattr(cli_mod, "_load", went_ahead)
    for inside in (tmp_path, tmp_path / "captures", tmp_path / "a" / "b"):
        code = cli_mod.main(["--root", str(tmp_path), "run", "--record", str(inside)])
        assert code == 2
        assert "refused" in capsys.readouterr().err
    assert not (tmp_path / "captures").exists()
    assert not cli_mod.inside_root(tmp_path / "project", tmp_path / "elsewhere")
    assert not cli_mod.inside_root(tmp_path / "project", tmp_path / "project-captures")


# --- 5. git ignores a capture placed in the repository -----------------------------


def test_a_capture_file_in_the_repository_is_ignored_by_git():
    name = capture.capture_name(7, {"id": 3, "platform": "workday"})
    assert name.endswith(capture.CAPTURE_SUFFIX)
    rules = [line.strip() for line in
             (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert f"*{capture.CAPTURE_SUFFIX}" in rules, (
        "no .gitignore rule for captures: one stray copy into the checkout and a "
        "`git add -A` publishes real employer data")

    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("no git checkout here; the rule's presence was checked above")
    for where in (name, f"vedetta/{name}", f"some/new/dir/{name}"):
        result = subprocess.run([git, "-C", str(ROOT), "check-ignore", "-q",
                                 "--no-index", where], capture_output=True, text=True)
        assert result.returncode == 0, (where, result.returncode, result.stderr)


# --- follow-up: a record run fails before it polls, never halfway ------------------


class _Reached(Exception):
    """The run got past every --record check and went on to load its config."""


def test_record_into_a_directory_already_holding_a_capture_is_refused(tmp_path,
                                                                      monkeypatch,
                                                                      capsys):
    root = tmp_path / "project"
    root.mkdir()
    used = tmp_path / "used"
    used.mkdir()
    (used / f"run-1-source-1-workday{capture.CAPTURE_SUFFIX}").write_text("{}")

    def went_ahead(args):
        raise AssertionError("the run went ahead into a directory that already "
                             "holds a capture: it would fail after the first poll "
                             "was committed")

    monkeypatch.setattr(cli_mod, "_load", went_ahead)
    code = cli_mod.main(["--root", str(root), "run", "--record", str(used)])
    assert code == 2
    assert "already holds 1 capture" in capsys.readouterr().err

    # An empty directory, made on the spot, passes: the checks come before the
    # config, and the probe file is gone afterwards.
    def reached(args):
        raise _Reached()

    monkeypatch.setattr(cli_mod, "_load", reached)
    fresh = tmp_path / "fresh" / "captures"
    with pytest.raises(_Reached):
        cli_mod.main(["--root", str(root), "run", "--record", str(fresh)])
    assert fresh.is_dir() and list(fresh.iterdir()) == []


def test_a_stale_probe_file_does_not_make_a_directory_unwritable(tmp_path):
    """A probe left behind by a run that died between creating and deleting it is
    not a reason to refuse: with a fixed probe name it was, as "not writable"."""
    directory = tmp_path / "captures"
    directory.mkdir()
    stale = directory / capture.PROBE_NAME
    stale.write_text("left over", encoding="utf-8")

    assert capture.prepare_directory(directory) is None
    assert sorted(p.name for p in directory.iterdir()) == [capture.PROBE_NAME], (
        "the new probe was not deleted, or the stale one was touched")


def test_a_value_json_cannot_hold_leaves_no_capture_file_behind(tmp_path):
    directory = tmp_path / "w"
    recorder = capture.Recorder(directory, inner=httpx.MockTransport(_tenant))
    adapter = SimpleNamespace(notes=[], incomplete=False)
    source = {"id": 1, "platform": "workday", "odd": object()}
    with pytest.raises(TypeError):
        recorder.write(1, source, set(), None, "2026-12-08",
                       capture.RecordingTransport(httpx.MockTransport(_tenant)),
                       [], adapter, None)
    left = list(directory.iterdir()) if directory.exists() else []
    assert left == [], f"a failed write left {left} behind"


# --- follow-up: what replay does not ask for, and what an error carries ------------


def test_a_recorded_request_replay_never_asks_for_is_a_difference(
        tmp_path, offline_config, monkeypatch):
    _, document = _record(tmp_path, offline_config, monkeypatch)
    document["exchanges"].append({
        "method": "GET", "url": f"{HOST}/never-asked", "request_body": "",
        "request_body_sha256": capture._sha256(b""), "status": 200, "headers": [],
        "body": ""})
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / f"x{capture.CAPTURE_SUFFIX}").write_text(json.dumps(document),
                                                      encoding="utf-8")
    [outcome] = capture.replay(extra)
    assert outcome.status == "differs", (outcome.status, outcome.details)
    assert f"1 recorded request(s) not asked: GET {HOST}/never-asked" in \
        outcome.details, outcome.details


def test_two_errors_differing_only_in_http_status_are_a_difference():
    def result(status):
        return capture.result_record(
            [], SimpleNamespace(notes=[], incomplete=False),
            AdapterError("HTTP refused", http_status=status))

    lines = capture.compare(result(429), result(503))
    assert lines and lines[0].startswith("error:"), (
        f"a 429 and a 503 with the same message compared equal: {lines}")
    assert result(429)["error"]["http_status"] == 429


# --- follow-up: the replay date, and sleeping -----------------------------------


def test_on_another_day_workday_is_never_called_identical(tmp_path, offline_config,
                                                          monkeypatch):
    directory, document = _record(tmp_path, offline_config, monkeypatch)
    assert document["captured_on"] != "2000-01-01"
    [outcome] = capture.replay(directory, today="2000-01-01")
    assert outcome.status == "identical except fields not comparable", (
        outcome.status, outcome.details)
    assert any("published_at, content_hash: not comparable: relative date" in line
               for line in outcome.details), outcome.details


def test_a_recorded_retry_replays_without_sleeping_and_sleep_is_restored(
        tmp_path, offline_config, monkeypatch):
    asked = {"n": 0}

    def flaky(request):
        if request.method == "GET":
            asked["n"] += 1
            if asked["n"] == 1:
                return httpx.Response(503)
        return _tenant(request)

    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    directory, document = _record(tmp_path, offline_config, monkeypatch, flaky)
    gets = [e["status"] for e in document["exchanges"] if e["method"] == "GET"]
    assert gets == [503, 200], gets
    assert any(s > 0 for s in slept), f"the recording never backed off: {slept}"

    calls: list[float] = []

    def forbidden(seconds):
        calls.append(seconds)
        raise AssertionError(f"replay slept for {seconds}s")

    monkeypatch.setattr(time, "sleep", forbidden)
    [outcome] = capture.replay(directory)
    assert calls == [], f"replay called the real time.sleep: {calls}"
    assert (outcome.status, outcome.details) == ("identical", []), outcome
    assert time.sleep is forbidden

    # Restored also when replay itself raises.
    broken = tmp_path / "broken"
    broken.mkdir()
    damaged = {k: v for k, v in document.items() if k != "exchanges"}
    (broken / f"b{capture.CAPTURE_SUFFIX}").write_text(json.dumps(damaged),
                                                       encoding="utf-8")
    with pytest.raises(KeyError):
        capture.replay(broken)
    assert time.sleep is forbidden


# --- follow-up: a session cookie is not kept at rest -----------------------------


def test_set_cookie_values_are_not_stored_and_replay_is_still_identical(
        tmp_path, offline_config, monkeypatch):
    secret = "tasting-room-secret-0042"

    def with_cookie(request):
        response = _tenant(request)
        response.headers["Set-Cookie"] = f"cellar_session={secret}; Path=/"
        return response

    directory, document = _record(tmp_path, offline_config, monkeypatch, with_cookie)
    [path] = list(directory.glob(f"*{capture.CAPTURE_SUFFIX}"))
    assert secret not in path.read_text(encoding="utf-8")
    cookies = [v for e in document["exchanges"] for k, v in e["headers"]
               if k.lower() == "set-cookie"]
    assert cookies and all(v == capture.REDACTED for v in cookies), cookies
    [outcome] = capture.replay(directory)
    assert (outcome.status, outcome.details) == ("identical", []), outcome
