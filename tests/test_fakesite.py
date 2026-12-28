"""The fake site's own tests: each guard in `fakesite` shown able to fail.

A harness that cannot fail makes every test built on it green for free. So each layer
gets a test here, and each test a mutant in `tests/mutations/sitemap_fetch.toml` that
`tools/mutation-check.py` runs to prove the test goes red without the guard.

H1-H4 are the four layers (closed world, socket guard, every adapter's client served
and identified, a client that bypasses `Adapter.client()` caught), and H7 the run-time
guard that keeps any other `site` from reaching a test, H8 the one exemption from the
network block (numeric 127.0.0.1, for a test marked `loopback`); X1-X4 cover the rest
of the contract (clock, ceiling, robots default, transport errors) with the same
discipline, X5-X9 the fixture's own teardown.

H6, the check that every mutant's anchor still occurs exactly once in its file, is
not here: it lives in `tests/mutations/check_anchors.py`, which the normal suite does
not collect and `tools/mutation-check.py` runs before any mutant. An anchor goes stale
whenever someone edits the line it names; that is a reason to update the table when
the mutants are next run, not a red test for whoever touched the line.
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

import fakesite
from fakesite import SENTINEL, Raise, Reply
from vedetta.adapters import ADAPTERS
from vedetta.adapters.base import USER_AGENT, Adapter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
Failed = pytest.fail.Exception


def identified(adapter_class=None):
    """An adapter ready to build its client: `Adapter.client()` refuses to build one
    until `identify(source)` has chosen a profile, and `{}` chooses the default.

    The generated projects of H7 get this same function, appended to each of their
    modules that calls it (`_with_identified`), so there is one definition."""
    from vedetta.adapters.base import Adapter

    adapter = (adapter_class or Adapter)()
    adapter.identify({})
    return adapter


# -- H1: the closed world -----------------------------------------------------

@pytest.mark.parametrize("case", ["unrouted", "exhausted"])
def test_h1_unrouted_request_fails_at_request_and_at_teardown(monkeypatch, case):
    site = fakesite.install(monkeypatch)
    url = "https://h1.example.invalid/jobs/1"
    with identified().client() as client:
        if case == "exhausted":
            site.sequence(url, Reply(200, "once"))
            assert client.get(url).text == "once"
        with pytest.raises(Failed, match="unrouted" if case == "unrouted" else "exhausted"):
            client.get(url)
    assert len(site.violations) == 1
    with pytest.raises(AssertionError, match=url.replace(".", r"\.")):
        site.assert_clean()


# -- H2: the socket guard, on numeric loopback (no DNS query) -----------------

def test_h2_socket_guard_records_and_fails_on_numeric_loopback(monkeypatch):
    site = fakesite.install(monkeypatch)
    with pytest.raises(Failed, match="getaddrinfo"):
        socket.getaddrinfo("127.0.0.1", 80)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(1.0)
        with pytest.raises(Failed, match="socket connect"):
            sock.connect(("127.0.0.1", 80))
        with pytest.raises(Failed, match="socket connect_ex"):
            sock.connect_ex(("127.0.0.1", 80))
    finally:
        sock.close()
    assert len(site.violations) == 3
    assert "127.0.0.1" in site.violations[1]
    assert "connect_ex" in site.violations[2] and "127.0.0.1" in site.violations[2]


# -- H3: every adapter's client is served by the fake site, and identified ----

@pytest.mark.parametrize("platform", sorted(ADAPTERS))
def test_h3_adapter_client_is_served_and_carries_user_agent(site, platform):
    url = f"https://h3.example.invalid/{platform}"
    site.route(url, 200, f"served {platform}")
    with identified(ADAPTERS[platform]).client() as client:
        response = client.get(url)
    assert response.status_code == 200
    assert response.text == f"served {platform}"
    assert site.urls() == [url]
    hit = site.requests[0]
    assert hit.headers.get("user-agent") == USER_AGENT
    assert SENTINEL not in hit.headers


# -- H4: a client that bypasses Adapter.client() is caught -------------------

@pytest.mark.parametrize("sentinel", ["missing", "wrong"])
def test_h4_bare_client_with_the_user_agent_still_fails(monkeypatch, sentinel):
    """`missing`: no sentinel header at all. `wrong`: the header is there but carries
    another site's token, so a check on mere presence would let it through."""
    site = fakesite.install(monkeypatch)
    url = "https://h4.example.invalid/sitemap.xml"
    site.route(url, 200, "<urlset/>")
    # Control: the route itself works through the adapter's client.
    with identified().client() as client:
        assert client.get(url).text == "<urlset/>"
    headers = {"User-Agent": USER_AGENT}
    if sentinel == "wrong":
        headers[SENTINEL] = fakesite.Site().token
        assert headers[SENTINEL] != site.token
    with httpx.Client(headers=headers) as bare:
        with pytest.raises(Failed, match=r"Adapter\.client\(\)"):
            bare.get(url)
    assert len(site.violations) == 1
    assert url in site.violations[0]


# -- H7: every test that asks for `site` gets conftest's, really installed ------

# The guard lives in tests/conftest.py (`pytest_fixture_setup`). It is exercised the
# only honest way: a small project is written to a temporary folder, with THIS
# conftest copied in, and run by a real pytest in a subprocess, so collection,
# fixture resolution and parametrization are pytest's own. Each case below is one
# test in that project: a GUARD_CASES test must fail at setup with the guard's
# message and never reach its call; a TEARDOWN_CASES test runs its call, which
# passes, and must then fail at teardown. `fakesite` and `vedetta` are imported
# from this tree.

GUARD_PROJECT = {
    "pytest.ini": "[pytest]\n",
    # Positive controls: the real `site`, and a test that does not use it at all.
    "test_ok.py": '''
from vedetta.adapters.base import Adapter

def test_uses_site(site):
    site.route("https://ok.example.invalid/", 200, "fine")
    with identified().client() as client:
        assert client.get("https://ok.example.invalid/").text == "fine"

def test_without_site(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKESITE_GUARD_PROBE", "1")
    assert tmp_path.exists()
''',
    "test_parametrize.py": '''
import pytest

@pytest.mark.parametrize("site", ["https://x.example.invalid"])
def test_parametrized(site):
    pass
''',
    "test_generate.py": '''
def pytest_generate_tests(metafunc):
    if "site" in metafunc.fixturenames:
        metafunc.parametrize("site", ["https://x.example.invalid"])

def test_generated(site):
    pass
''',
    "test_module_def.py": '''
import pytest
import fakesite

@pytest.fixture()
def site(monkeypatch):
    yield fakesite.install(monkeypatch)

def test_module_def(site):
    pass
''',
    "sub/conftest.py": '''
import pytest
import fakesite

@pytest.fixture()
def site(monkeypatch):
    yield fakesite.install(monkeypatch)
''',
    "sub/test_sub.py": '''
def test_sub_conftest(site):
    pass
''',
    "test_alias.py": '''
import pytest as pt
import fakesite

@pt.fixture(name="site")
def anything(monkeypatch):
    yield fakesite.install(monkeypatch)

def test_alias(site):
    pass
''',
    "test_module_getattr.py": '''
import pytest
import fakesite

def _make(monkeypatch):
    yield fakesite.install(monkeypatch)

def __getattr__(name):
    if name == "site":
        return pytest.fixture(_make)
    raise AttributeError(name)

def __dir__():
    return [*globals(), "site"]

def test_module_getattr(site):
    pass
''',
    "test_marker.py": '''
from _pytest.fixtures import FixtureFunctionMarker
import fakesite

def _make(monkeypatch):
    yield fakesite.install(monkeypatch)

shadow = FixtureFunctionMarker(scope="function", params=None, name="site",
                               _ispytest=True)(_make)

def test_marker(site):
    pass
''',
    "test_monkeypatch_override.py": '''
import pytest

class _Inert:
    def setattr(self, *args, **kwargs):
        pass

    def undo(self):
        pass

@pytest.fixture()
def monkeypatch():
    return _Inert()

def test_monkeypatch_override(site):
    pass
''',
    # A genuine MonkeyPatch, tampered with: passes the class check, installs nothing.
    "test_tampered_monkeypatch.py": '''
import pytest

@pytest.fixture()
def monkeypatch():
    patcher = pytest.MonkeyPatch()
    patcher.setattr = lambda *args, **kwargs: None
    yield patcher
    patcher.undo()

def test_tampered_monkeypatch(site):
    pass
''',
    # Another conftest answers the first-result hook for `site` itself: the fixture
    # pytest reports is the real one, the value is not.
    "hook_object/conftest.py": '''
def pytest_fixture_setup(fixturedef, request):
    if fixturedef.argname == "site":
        value = "https://not-a-site.example.invalid"
        fixturedef.cached_result = (value, fixturedef.cache_key(request), None)
        return value
''',
    "hook_object/test_hook_object.py": '''
def test_hook_answers_object(site):
    pass
''',
    "hook_site/conftest.py": '''
import fakesite

def pytest_fixture_setup(fixturedef, request):
    if fixturedef.argname == "site":
        value = fakesite.Site()
        fixturedef.cached_result = (value, fixturedef.cache_key(request), None)
        return value
''',
    "hook_site/test_hook_site.py": '''
def test_hook_answers_bare_site(site):
    pass
''',
    # Teardown: a site installed by hand outside the harness's own tests.
    "test_forgot.py": '''
import fakesite
from vedetta.adapters.base import Adapter

def test_forgot_the_fixture(monkeypatch):
    site = fakesite.install(monkeypatch)
    site.route("https://f.example.invalid/", 200, "ok")
    with identified().client() as client:
        assert client.get("https://f.example.invalid/").text == "ok"
''',
    # ... which the harness's own module may do: a positive control for the exemption.
    "test_fakesite.py": '''
import fakesite

def test_hand_install_is_allowed_here(monkeypatch):
    fakesite.install(monkeypatch)
''',
    # Teardown: the patches undone, or one replaced, while the test runs.
    "test_undo.py": '''
def test_undo_mid_test(site, monkeypatch):
    monkeypatch.undo()
''',
    "test_own_transport.py": '''
import httpx

def test_own_transport(site, monkeypatch):
    mock = httpx.MockTransport(lambda request: httpx.Response(200, text="faked"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                        lambda transport, request: mock.handle_request(request))
    with httpx.Client() as client:
        assert client.get("https://own.example.invalid/").text == "faked"
''',
    # Teardown: the harness's own pattern copied into a module - a session generator
    # driven to its `yield` and never resumed, a violation swallowed on the way.
    "test_halfway.py": '''
import pytest
import fakesite
from vedetta.adapters.base import Adapter

def test_session_left_halfway(monkeypatch):
    site = next(fakesite.session(monkeypatch))
    with identified().client() as client:
        with pytest.raises(pytest.fail.Exception):
            client.get("https://never-routed.example.invalid/")
    assert site.violations
''',
    # ... and the same inside a hook answering for `site`: the value is a real,
    # installed site, so the setup guard is satisfied; its checks never run.
    "hook_session/conftest.py": '''
import fakesite

def pytest_fixture_setup(fixturedef, request):
    if fixturedef.argname == "site":
        value = next(fakesite.session(request.getfixturevalue("monkeypatch")))
        fixturedef.cached_result = (value, fixturedef.cache_key(request), None)
        return value
''',
    "hook_session/test_hook_session.py": '''
import pytest
from vedetta.adapters.base import Adapter

def test_hook_answers_with_a_session(site):
    with identified().client() as client:
        with pytest.raises(pytest.fail.Exception):
            client.get("https://never-routed.example.invalid/")
''',
    # Call: a test that forgot `site` altogether and reached for the network, with
    # an error-path assertion that the real "unreachable" would have satisfied.
    "test_no_site_network.py": '''
import httpx
from vedetta.adapters.base import Adapter

def test_forgot_site_and_went_out():
    with identified().client() as client:
        try:
            client.get("https://down.example.invalid/")
        except httpx.ConnectError:
            pass
''',
    # The two socket legs on their own, numeric loopback (no name lookup first).
    "test_no_site_socket.py": '''
import socket

def test_connect_without_site():
    sock = socket.socket()
    sock.settimeout(0.5)
    try:
        sock.connect(("127.0.0.1", 9))
    except OSError:
        pass
    finally:
        sock.close()

def test_connect_ex_without_site():
    sock = socket.socket()
    sock.settimeout(0.5)
    try:
        sock.connect_ex(("127.0.0.1", 9))
    finally:
        sock.close()
''',
    # A module-scoped fixture, built before any function-scoped one and unable to
    # use `site` at all, caching an error-path fetch for the module.
    "test_module_fixture_network.py": '''
import httpx
import pytest
from vedetta.adapters.base import Adapter

@pytest.fixture(scope="module")
def unreachable():
    with identified().client() as client:
        try:
            client.get("https://down.example.invalid/")
        except httpx.ConnectError as exc:
            return type(exc).__name__

def test_error_path(unreachable):
    assert unreachable == "ConnectError"
''',
    # Another spelling of the import (an IDE's, say): a second copy of fakesite with
    # its own record, and a hand install with a swallowed violation inside it.
    "test_second_copy.py": '''
import pytest
from tests import fakesite
from vedetta.adapters.base import Adapter

def test_second_copy_hand_install(monkeypatch):
    fakesite.install(monkeypatch)
    with identified().client() as client:
        with pytest.raises(pytest.fail.Exception):
            client.get("https://never-routed.example.invalid/")
''',
}

GUARD_REPORTER = '''
import json, os

_reports = {}


def pytest_runtest_logreport(report):
    _reports.setdefault(report.nodeid, {})[report.when] = [report.outcome,
                                                           report.longreprtext]


def pytest_collectreport(report):
    if report.failed:
        _reports.setdefault(report.nodeid, {})["collect"] = [report.outcome,
                                                             report.longreprtext]


def pytest_sessionfinish(session, exitstatus):
    with open(os.environ["FAKESITE_GUARD_OUT"], "w", encoding="utf-8") as handle:
        json.dump({"reports": _reports, "exitstatus": int(exitstatus)}, handle)
'''

# case -> (inner node id, what the guard must say at its setup)
GUARD_CASES = {
    "parametrize": ("test_parametrize.py::test_parametrized[https://x.example.invalid]",
                    "parametrizes `site`"),
    "generate-tests": ("test_generate.py::test_generated[https://x.example.invalid]",
                       "parametrizes `site`"),
    "module-def": ("test_module_def.py::test_module_def",
                   "test_module_def.py:5, not from tests/conftest.py"),
    "sub-conftest": ("sub/test_sub.py::test_sub_conftest",
                     "sub/conftest.py:5, not from tests/conftest.py"),
    "alias-name": ("test_alias.py::test_alias", "test_alias.py:5, not from"),
    "module-getattr": ("test_module_getattr.py::test_module_getattr",
                       "test_module_getattr.py:5, not from"),
    "hand-built-marker": ("test_marker.py::test_marker", "test_marker.py:5, not from"),
    "monkeypatch-override": ("test_monkeypatch_override.py::test_monkeypatch_override",
                             "overrides `monkeypatch`"),
    "tampered-monkeypatch": ("test_tampered_monkeypatch.py::test_tampered_monkeypatch",
                             "got a site that is not installed: "
                             "httpx.HTTPTransport.handle_request"),
    "hook-answers-object": ("hook_object/test_hook_object.py::test_hook_answers_object",
                            "was handed 'str' as `site`"),
    "hook-answers-bare-site": ("hook_site/test_hook_site.py::test_hook_answers_bare_site",
                               "got a site that is not installed"),
}

# Failures at teardown: the call ran, then the guard (or the fixture) refused it.
TEARDOWN_CASES = {
    "forgot-fixture": ("test_forgot.py::test_forgot_the_fixture",
                       "fakesite guard: test_forgot.py::test_forgot_the_fixture "
                       "has a fake site whose teardown checks never ran"),
    "session-left-halfway": ("test_halfway.py::test_session_left_halfway",
                             "fakesite guard: test_halfway.py::test_session_left_halfway"
                             " has a fake site whose teardown checks never ran"),
    "hook-answers-with-session": (
        "hook_session/test_hook_session.py::test_hook_answers_with_a_session",
        "fakesite guard: hook_session/test_hook_session.py::"
        "test_hook_answers_with_a_session has a fake site whose teardown checks "
        "never ran"),
    "undo-mid-test": ("test_undo.py::test_undo_mid_test",
                      "fakesite: the fake site is no longer installed"),
    "own-transport": ("test_own_transport.py::test_own_transport",
                      "httpx.HTTPTransport.handle_request undone or replaced"),
}

# Failures in the call: a test that never asked for `site` reaches for the network.
# case -> (inner node id, phase that must fail, what it must say). A module-scoped
# fixture fails at the setup of the test that needs it; the rest in the call.
CALL_CASES = {
    "forgot-site-network": ("test_no_site_network.py::test_forgot_site_and_went_out",
                            "call",
                            "fakesite guard: the network was reached "
                            "(socket.getaddrinfo) outside the `site` fixture"),
    "forgot-site-connect": ("test_no_site_socket.py::test_connect_without_site", "call",
                            "the network was reached (socket.socket.connect) outside"),
    "forgot-site-connect_ex": ("test_no_site_socket.py::test_connect_ex_without_site",
                               "call", "the network was reached "
                               "(socket.socket.connect_ex) outside"),
    "module-fixture-network": ("test_module_fixture_network.py::test_error_path",
                               "setup", "fakesite guard: the network was reached "
                               "(socket.getaddrinfo) outside the `site` fixture"),
}

# Failures at collection: a module that would import a second copy of fakesite.
COLLECT_CASES = {
    "second-copy": ("test_second_copy.py",
                    "fakesite must be imported as `import fakesite`, not as "
                    "'tests.fakesite'"),
}
CONTROLS = ("test_ok.py::test_uses_site", "test_ok.py::test_without_site",
            "test_fakesite.py::test_hand_install_is_allowed_here")


def _conftest_text() -> str:
    with open(os.path.join(ROOT, "tests", "conftest.py"), encoding="utf-8") as handle:
        return handle.read()


@pytest.fixture(scope="module")
def guard_run(tmp_path_factory):
    """Run the project once per module; return its per-phase reports."""
    files = dict(GUARD_PROJECT)
    files["conftest.py"] = _conftest_text()
    return _run_project(tmp_path_factory.mktemp("guard"), files)


# A project of its own, because the case lives in the ROOT conftest: a session
# autouse fixture whose name sorts before anything the guard might name, that fetches
# and swallows the ConnectError. Fixtures of one scope start in alphabetical order,
# so a block installed as a fixture would come after it; this one must still fail.
# (In the shared project it would fail every other case's setup with it.)
FEED_FIXTURE = '''


@pytest.fixture(scope="session", autouse=True)
def _cached_feed():
    import httpx
    from vedetta.adapters.base import Adapter

    with identified().client() as client:
        try:
            client.get("https://down.example.invalid/")
        except httpx.ConnectError as exc:
            return type(exc).__name__
'''
FEED_NODE = "test_feed.py::test_feed_is_unreachable"


@pytest.fixture(scope="module")
def feed_run(tmp_path_factory):
    files = {
        "pytest.ini": "[pytest]\n",
        "conftest.py": _conftest_text() + FEED_FIXTURE,
        "test_feed.py": "def test_feed_is_unreachable(_cached_feed):\n"
                        "    assert _cached_feed == 'ConnectError'\n",
    }
    return _run_project(tmp_path_factory.mktemp("feed"), files)


def _with_identified(text: str) -> str:
    """`text` with `identified` defined at its end when it calls it. At the end, so
    the line numbers the guard reports for a module's own fixtures do not move."""
    if "identified(" not in text:
        return text
    return text + "\n\n" + inspect.getsource(identified)


def _run_project(base, files):
    project, plugin = base / "project", base / "plugin"
    plugin.mkdir()
    (plugin / "fakesite_guard_reporter.py").write_text(GUARD_REPORTER, encoding="utf-8")
    for rel, text in files.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_with_identified(text), encoding="utf-8")
    out = base / "result.json"
    env = dict(os.environ)
    env["FAKESITE_GUARD_OUT"] = str(out)
    env["PYTHONPATH"] = os.pathsep.join([ROOT, os.path.join(ROOT, "tests"), str(plugin)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "fakesite_guard_reporter",
         "-p", "no:cacheprovider", "-o", "addopts=", "--continue-on-collection-errors"],
        cwd=project, env=env, capture_output=True, text=True, timeout=120)
    if not out.exists():
        return {"reports": {}, "exitstatus": done.returncode,
                "output": done.stdout[-3000:] + done.stderr[-3000:]}
    with open(out, encoding="utf-8") as handle:
        result = json.load(handle)
    result["output"] = done.stdout[-3000:]
    return result


@pytest.mark.parametrize("case", sorted(GUARD_CASES))
def test_h7_guard_refuses_any_site_but_conftests(guard_run, case):
    node, message = GUARD_CASES[case]
    phases = guard_run["reports"].get(node)
    assert phases, (node, sorted(guard_run["reports"]), guard_run["output"])
    outcome, text = phases.get("setup", ["not run", ""])
    assert outcome == "failed", phases
    assert "fakesite guard: " + node in text, text
    assert message in text.replace("\\", "/"), text
    assert "call" not in phases, phases


@pytest.mark.parametrize("case", sorted(TEARDOWN_CASES))
def test_h7_guard_fails_at_teardown_what_setup_cannot_see(guard_run, case):
    node, message = TEARDOWN_CASES[case]
    phases = guard_run["reports"].get(node)
    assert phases, (node, sorted(guard_run["reports"]), guard_run["output"])
    # The test body itself ran and passed: the failure is the harness's, not its own.
    assert phases.get("call", ["not run"])[0] == "passed", phases
    outcome, text = phases.get("teardown", ["not run", ""])
    assert outcome == "failed", phases
    assert message in text, text


def test_h7_guard_leaves_the_real_site_and_other_tests_alone(guard_run):
    reports = guard_run["reports"]
    for node in CONTROLS:
        phases = reports.get(node, {})
        assert {when: got[0] for when, got in phases.items()} == {
            "setup": "passed", "call": "passed", "teardown": "passed"}, (node, phases)
    # Nothing else in the project errored for another reason (an import, a typo):
    # every node is either a control above or one of the guard's cases.
    assert set(reports) == ({node for node, _ in GUARD_CASES.values()}
                            | {node for node, _ in TEARDOWN_CASES.values()}
                            | {node for node, _, _ in CALL_CASES.values()}
                            | {node for node, _ in COLLECT_CASES.values()}
                            | set(CONTROLS)), sorted(reports)


@pytest.mark.parametrize("case", sorted(CALL_CASES))
def test_h7_guard_blocks_the_network_for_a_test_without_site(guard_run, case):
    node, phase, message = CALL_CASES[case]
    phases = guard_run["reports"].get(node)
    assert phases, (node, sorted(guard_run["reports"]), guard_run["output"])
    outcome, text = phases.get(phase, ["not run", ""])
    assert outcome == "failed", phases
    assert message in text, text


@pytest.mark.parametrize("case", sorted(COLLECT_CASES))
def test_h7_guard_refuses_a_second_copy_of_fakesite(guard_run, case):
    node, message = COLLECT_CASES[case]
    phases = guard_run["reports"].get(node)
    assert phases, (node, sorted(guard_run["reports"]), guard_run["output"])
    outcome, text = phases.get("collect", ["not run", ""])
    assert outcome == "failed", phases
    assert message in text, text


def test_h7_guard_blocks_the_network_before_any_fixture(feed_run):
    """A session autouse fixture named `_cached_feed`, in the root conftest, that
    fetches and swallows the ConnectError: the block must already be in place."""
    phases = feed_run["reports"].get(FEED_NODE)
    assert phases, (FEED_NODE, sorted(feed_run["reports"]), feed_run["output"])
    outcome, text = phases.get("setup", ["not run", ""])
    assert outcome == "failed", phases
    assert ("fakesite guard: the network was reached (socket.getaddrinfo) outside "
            "the `site` fixture") in text, text
    assert set(feed_run["reports"]) == {FEED_NODE}, sorted(feed_run["reports"])


# -- H8: the `loopback` marker lets through numeric 127.0.0.1 and nothing else --

# Run here and not in a generated project: the exemption is a property of the network
# block this very module runs under, and the mutants change that block in place.

@pytest.fixture()
def loopback_at_setup():
    """What numeric loopback does at a test's setup, which is outside its call."""
    try:
        socket.getaddrinfo("127.0.0.1", 9)
    except Failed:
        return "refused"
    return "reached"


@pytest.mark.loopback
def test_h8_a_marked_test_reaches_a_server_on_numeric_loopback(loopback_at_setup):
    assert loopback_at_setup == "refused"  # its fixtures get no exemption
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(2)
    server.settimeout(2.0)
    port = server.getsockname()[1]
    client = probe = None
    try:
        assert socket.getaddrinfo("127.0.0.1", port, socket.AF_INET,
                                  socket.SOCK_STREAM)[0][4] == ("127.0.0.1", port)
        client = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        server.accept()[0].close()
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(2.0)
        assert probe.connect_ex(("127.0.0.1", port)) == 0
        server.accept()[0].close()
    finally:
        for sock in (client, probe, server):
            if sock is not None:
                sock.close()


# Each refused address is tried on a socket that is already CLOSED: the block must
# refuse it before the real call, and if it ever let one through, the real call fails
# on the closed socket (OSError, not the guard's failure) without sending a packet.
@pytest.mark.loopback
@pytest.mark.parametrize("host", ["localhost", "127.0.0.2", "10.0.0.1", "::1"])
def test_h8_a_marked_test_is_still_refused_every_other_address(host):
    with pytest.raises(Failed, match=r"\(socket\.getaddrinfo\) outside"):
        socket.getaddrinfo(host, 9)
    ipv6 = ":" in host
    sock = socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET)
    sock.close()
    address = (host, 9, 0, 0) if ipv6 else (host, 9)
    with pytest.raises(Failed, match=r"\(socket\.socket\.connect\) outside"):
        sock.connect(address)
    with pytest.raises(Failed, match=r"\(socket\.socket\.connect_ex\) outside"):
        sock.connect_ex(address)


def test_h8_an_unmarked_test_is_refused_numeric_loopback(loopback_at_setup):
    """Defined after the marked tests, so its setup also shows that their exemption
    ended with their call."""
    assert loopback_at_setup == "refused"
    with pytest.raises(Failed, match=r"\(socket\.getaddrinfo\) outside"):
        socket.getaddrinfo("127.0.0.1", 9)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.close()
    with pytest.raises(Failed, match=r"\(socket\.socket\.connect\) outside"):
        sock.connect(("127.0.0.1", 9))
    with pytest.raises(Failed, match=r"\(socket\.socket\.connect_ex\) outside"):
        sock.connect_ex(("127.0.0.1", 9))


# -- X1-X4: the rest of the contract -----------------------------------------

def test_x1_sleep_and_monotonic_move_together_and_stamp_requests(site):
    url = "https://x1.example.invalid/page"
    site.route(url, 200, "ok")
    before = time.monotonic()
    time.sleep(5)
    assert time.monotonic() - before == 5
    with identified().client() as client:
        client.get(url)
    assert site.requests[0].t == before + 5
    assert site.clock.sleeps == [5]


def test_x2_ceiling_fails_only_over_the_limit():
    fakesite.check_ceiling(fakesite.CEILING_SECONDS - 0.01)
    with pytest.raises(Failed, match="ceiling"):
        fakesite.check_ceiling(fakesite.CEILING_SECONDS + 0.01)
    assert fakesite.CEILING_SECONDS == 2.0


def test_x3_robots_defaults_to_a_declared_404_and_a_route_overrides_it(site):
    with identified().client() as client:
        default = client.get("https://x3.example.invalid/robots.txt")
        site.route("https://x3b.example.invalid/robots.txt", 200, "Sitemap: x")
        routed = client.get("https://x3b.example.invalid/robots.txt")
    assert default.status_code == 404
    assert routed.status_code == 200 and routed.text == "Sitemap: x"
    assert site.violations == []


def test_x4_a_transport_error_route_raises_the_httpx_error(site):
    url = "https://x4.example.invalid/sitemap.xml"
    site.fail_transport(url)
    site.sequence("https://x4.example.invalid/a", Raise(httpx.ReadTimeout), Reply(200, "b"))
    with identified().client() as client:
        with pytest.raises(httpx.ConnectError):
            client.get(url)
        with pytest.raises(httpx.ReadTimeout):
            client.get("https://x4.example.invalid/a")
        assert client.get("https://x4.example.invalid/a").text == "b"
    assert site.violations == []
    assert len(site.requests) == 3


# -- X5: the fixture's own teardown, driven inside the call phase -------------

@pytest.mark.parametrize("case", ["clean", "violation", "ceiling", "both"])
def test_x5_session_teardown_checks_closed_world_and_ceiling(monkeypatch, case):
    """`site` is `yield from fakesite.session(...)`; this drives that generator, so
    the checks it runs on the way out are tested rather than trusted."""
    over = case in ("ceiling", "both")
    ticks = iter([0.0, fakesite.CEILING_SECONDS + 0.5 if over else 0.1])
    gen = fakesite.session(monkeypatch, clock=lambda: next(ticks))
    site = next(gen)
    url = "https://x5.example.invalid/never-routed"
    if case in ("violation", "both"):
        with identified().client() as client:
            with pytest.raises(Failed, match="unrouted"):
                client.get(url)
    if case == "clean":
        with pytest.raises(StopIteration):
            next(gen)
    elif case == "violation":
        with pytest.raises(AssertionError, match=url.replace(".", r"\.")):
            next(gen)
    else:
        with pytest.raises(Failed, match="ceiling") as raised:
            next(gen)
        if case == "both":
            # The ceiling ran although the closed-world check raised first.
            assert isinstance(raised.value.__context__, AssertionError)
            assert url in str(raised.value.__context__)


# -- X6: the `site` fixture is that generator, and is not autouse -------------

def test_x6_site_fixture_delegates_to_session_and_is_not_autouse():
    """X5 tests `fakesite.session`; this pins that the fixture really is it: `site`
    is `_site_session` registered as it stands, and `_site_session` only delegates."""
    with open(os.path.join(ROOT, "tests", "conftest.py"), encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    registrations = [ast.unparse(node) for node in tree.body
                     if isinstance(node, ast.Assign) and any(
                         isinstance(t, ast.Name) and t.id == "site" for t in node.targets)]
    assert registrations == ["site = pytest.fixture(name='site')(_site_session)"], \
        registrations
    [body] = [node for node in tree.body
              if isinstance(node, ast.FunctionDef) and node.name == "_site_session"]
    assert body.decorator_list == []
    # Not rebound after its definition: the name X7 calls is the function registered.
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Name)
                and node.id == "_site_session" and not isinstance(node.ctx, ast.Load)]
    assert [n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.name == "_site_session"] == ["_site_session"]
    delegations = [ast.unparse(node) for node in ast.walk(body)
                   if isinstance(node, ast.YieldFrom)]
    assert delegations == ["(yield from fakesite.session(monkeypatch))"], delegations
    assert not [node for node in ast.walk(body) if isinstance(node, ast.Yield)]


# -- X7: the REAL `site` fixture body, driven by hand -------------------------

@pytest.mark.parametrize("case", ["violation", "ceiling"])
def test_x7_real_site_fixture_teardown_raises(monkeypatch, case):
    """X5 tests `fakesite.session` and X6 reads the fixture's text; neither would see
    a fixture that delegates but swallows or disarms the checks. This runs
    `conftest._site_session`, the plain function conftest registers as `site` (X6
    pins that registration, H7 that no module shadows it), from the conftest pytest
    loaded. No pytest internals are needed to reach it.

    X6's pin is static; the identity check below is the same fact at run time, so a
    rebinding of `conftest._site_session` from anywhere, or a `site` registered on
    another function, is seen too. `inspect.unwrap` follows `__wrapped__`, which
    pytest's fixture object carries because it is built with `functools`' wrapper
    helpers; if that ever stops, this fails rather than passes.
    """
    import conftest

    body = conftest._site_session
    assert inspect.unwrap(conftest.site) is body, (conftest.site, body)
    url = "https://x7.example.invalid/never-routed"
    if case == "ceiling":
        ticks = iter([0.0, fakesite.CEILING_SECONDS + 0.5])
        monkeypatch.setattr(fakesite, "_real_perf_counter", lambda: next(ticks))
    gen = body(monkeypatch)
    site = next(gen)
    assert isinstance(site, fakesite.Site)
    if case == "violation":
        with identified().client() as client:
            with pytest.raises(Failed, match="unrouted"):
                client.get(url)
        with pytest.raises(AssertionError, match=url.replace(".", r"\.")):
            next(gen)
    else:
        with pytest.raises(Failed, match="ceiling"):
            next(gen)


# -- X8: a test that swaps out a teardown check fails at teardown --------------

@pytest.mark.parametrize("swap", ["class", "instance", "ceiling"])
def test_x8_teardown_fails_when_a_test_swaps_its_checks(monkeypatch, swap):
    """The disarm X7 shows for the fixture, done instead by a test to itself: patch
    `assert_clean` (on the class or on its site) or `check_ceiling`, then break the
    closed world. Teardown must still fail, and say why."""
    ticks = iter([0.0, 0.1])
    gen = fakesite.session(monkeypatch, clock=lambda: next(ticks))
    site = next(gen)
    if swap == "class":
        monkeypatch.setattr(fakesite.Site, "assert_clean", lambda self: None)
    elif swap == "instance":
        monkeypatch.setattr(site, "assert_clean", lambda: None, raising=False)
    else:
        monkeypatch.setattr(fakesite, "check_ceiling", lambda *args, **kwargs: None)
    with identified().client() as client:
        with pytest.raises(Failed, match="unrouted"):
            client.get("https://x8.example.invalid/never-routed")
    with pytest.raises(Failed, match="teardown checks replaced") as raised:
        next(gen)
    assert {"class": "Site.assert_clean", "instance": "on the site itself",
            "ceiling": "fakesite.check_ceiling"}[swap] in str(raised.value)


# -- X9: a patch undone or replaced during the test fails at teardown ------------

PATCHED = {
    "transport": (httpx.HTTPTransport, "handle_request",
                  "httpx.HTTPTransport.handle_request"),
    "client": (Adapter, "client", "Adapter.client"),
    "getaddrinfo": (socket, "getaddrinfo", "socket.getaddrinfo"),
    "connect": (socket.socket, "connect", "socket.socket.connect"),
    "connect_ex": (socket.socket, "connect_ex", "socket.socket.connect_ex"),
    "sleep": (time, "sleep", "time.sleep"),
    "monotonic": (time, "monotonic", "time.monotonic"),
}


def test_x9_session_installs_every_patch(monkeypatch):
    """What the guard checks after `site` is set up, checked here in the call phase:
    the session's site has all seven patches in place, and a clean test tears down
    cleanly. A layer that stopped installing would fail every `site` test at setup;
    this is where that failure is measured."""
    ticks = iter([0.0, 0.1])
    gen = fakesite.session(monkeypatch, clock=lambda: next(ticks))
    site = next(gen)
    assert site.not_installed() == []
    # `checked` means "the teardown checks were reached", not "installed by session".
    assert not site.checked
    with pytest.raises(StopIteration):
        next(gen)
    assert site.checked


@pytest.mark.parametrize("swap", sorted(PATCHED) + ["undo"])
def test_x9_teardown_fails_when_a_patch_is_undone_or_replaced(monkeypatch, swap):
    """Each of the seven patches, replaced alone, is named at teardown; `undo` (the
    likeliest accident) takes them all away and all seven are named."""
    ticks = iter([0.0, 0.1])
    gen = fakesite.session(monkeypatch, clock=lambda: next(ticks))
    site = next(gen)
    assert site.not_installed() == []
    if swap == "undo":
        monkeypatch.undo()
        expected = [what for _, _, what in PATCHED.values()]
    else:
        owner, name, what = PATCHED[swap]
        monkeypatch.setattr(owner, name, lambda *args, **kwargs: None)
        expected = [what]
    with pytest.raises(Failed, match="no longer installed") as raised:
        next(gen)
    text = str(raised.value)
    named = text.split("real world: ", 1)[1].split(" undone or replaced", 1)[0]
    assert sorted(named.split(", ")) == sorted(expected), text


# -- X10: the ceiling counts the test's own call phase, nothing else -----------

# A project of its own, run by a real pytest like H7, because what matters is the
# order pytest sets fixtures up in: `site` comes from the module's `usefixtures`, so
# it starts BEFORE the function fixtures the test names. The clock is virtual (the
# fixtures and the tests advance it; nothing sleeps), and the project's conftest is
# this tree's conftest plus the clock.
CEILING_CLOCK = '''


import fakesite as _fakesite

_virtual = [0.0]

for _name in ("_real_perf_counter", "_call_clock"):
    if hasattr(_fakesite, _name):
        setattr(_fakesite, _name, lambda: _virtual[0])


@pytest.fixture
def advance():
    return lambda seconds: _virtual.__setitem__(0, _virtual[0] + seconds)
'''

CEILING_PROJECT = {
    "pytest.ini": "[pytest]\n",
    "test_ceiling.py": '''
import pytest

pytestmark = pytest.mark.usefixtures("site")


@pytest.fixture
def slow_setup(advance):
    advance(2.5)


@pytest.fixture
def slow_teardown(advance):
    yield
    advance(2.5)


def test_slow_fixture_set_up_after_site(slow_setup):
    pass


def test_slow_fixture_torn_down_before_site(slow_teardown):
    pass


def test_slow_body(advance):
    advance(2.5)


def test_quick_body(advance):
    advance(1.5)
''',
    # A test without `site` whose call is slow, then a `site` test whose later fixture
    # fails at setup, so its call never runs: the first test's span must not leak.
    "test_leftover.py": '''
import pytest


def test_slow_without_site(advance):
    advance(2.5)


@pytest.fixture
def broken_setup():
    raise RuntimeError("setup failed")


@pytest.mark.usefixtures("site", "broken_setup")
def test_site_test_whose_call_never_runs():
    pass
''',
}


@pytest.fixture(scope="module")
def ceiling_run(tmp_path_factory):
    files = dict(CEILING_PROJECT)
    files["conftest.py"] = _conftest_text() + CEILING_CLOCK
    return _run_project(tmp_path_factory.mktemp("ceiling"), files)


@pytest.mark.parametrize("node", ["test_slow_fixture_set_up_after_site",
                                  "test_slow_fixture_torn_down_before_site",
                                  "test_quick_body"])
def test_x10_slow_fixtures_around_the_call_do_not_trip_the_ceiling(ceiling_run, node):
    phases = ceiling_run["reports"].get("test_ceiling.py::" + node)
    assert phases, (node, sorted(ceiling_run["reports"]), ceiling_run["output"])
    assert {when: got[0] for when, got in phases.items()} == {
        "setup": "passed", "call": "passed", "teardown": "passed"}, phases


def test_x10_a_slow_test_body_still_trips_the_ceiling(ceiling_run):
    phases = ceiling_run["reports"].get("test_ceiling.py::test_slow_body")
    assert phases, (sorted(ceiling_run["reports"]), ceiling_run["output"])
    assert phases["call"][0] == "passed", phases
    outcome, text = phases.get("teardown", ["not run", ""])
    assert outcome == "failed", phases
    assert "test took 2.50s of real time, over the 2.0s ceiling" in text, text


def test_x10_a_call_span_from_an_earlier_test_is_not_reused(ceiling_run):
    phases = ceiling_run["reports"].get("test_leftover.py::test_site_test_whose_call_never_runs")
    assert phases, (sorted(ceiling_run["reports"]), ceiling_run["output"])
    assert phases["setup"][0] == "failed", phases
    assert "call" not in phases, phases
    assert phases.get("teardown", ["not run", ""])[0] == "passed", phases
