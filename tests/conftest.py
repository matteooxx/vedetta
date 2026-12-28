"""Shared fixtures.

The important one is `offline_config`. The example watchlist ships two *verified*
sources, so any test that started a run was quietly reaching out to two job boards
over the network: slow, flaky on a train, and rude to a platform that never asked to
host a test suite. It also made the run report itself as seeding,
which hid the very behaviour one of those tests was there to check.
"""
from __future__ import annotations

import os
import shutil
import socket
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES = os.path.join(ROOT, "config")

# One employer, one source, deliberately without verified_on: stored, never polled.
# A run against this configuration does everything a real run does except talk to
# anybody.
UNVERIFIED_WATCHLIST = """employers:
  - key: example-corp
    display_name: Example Corp
    channel: private
    careers_url: https://example.invalid/careers
    sources:
      - platform: greenhouse
        identifier: examplecorp
        discovered_by: manifest
"""


@pytest.fixture()
def offline_config(tmp_path):
    """A configuration directory whose sources are all unverified."""
    directory = tmp_path / "config"
    directory.mkdir()
    for name in ("profile", "rules", "settings"):
        shutil.copy(os.path.join(EXAMPLES, f"{name}.example.yaml"),
                    directory / f"{name}.example.yaml")
    (directory / "watchlist.yaml").write_text(UNVERIFIED_WATCHLIST, encoding="utf-8")
    return str(directory)


def _site_session(monkeypatch):
    """A fake careers site below `Adapter.client()`, with no network and virtual time.

    This is the body of the `site` fixture below, kept as a plain function so that a
    test can drive the very function pytest registers (X7 in tests/test_fakesite.py)
    without reaching into pytest's private fixture wrapper.

    Not autouse: only the modules that drive a real adapter `fetch` ask for it. On the
    way out it fails the test if any request left the closed world (an unrouted URL, a
    reply sequence run dry, a client not made by `Adapter.client()`, a socket opened),
    and if the test took more than `fakesite.CEILING_SECONDS` of real time.
    """
    # Imported here, not at the top: the rest of the suite keeps its import order.
    import fakesite

    yield from fakesite.session(monkeypatch)


# Defined here and nowhere else: anything else answering to `site` for a test would
# skip both teardown checks. The guard below refuses it when that test sets up.
site = pytest.fixture(name="site")(_site_session)

# The network block, held from `pytest_configure` to `pytest_unconfigure`.
_NETWORK_BLOCK: pytest.MonkeyPatch | None = None

# The one address a test marked `loopback` may reach, spelled the one way it may be
# reached: numeric, so no name is ever looked up.
LOOPBACK_ADDRESS = "127.0.0.1"

# True only while the call of a test marked `loopback` runs; see `pytest_runtest_call`.
_LOOPBACK_CALL = False


def _block_network() -> pytest.MonkeyPatch:
    """`socket.getaddrinfo`, `socket.socket.connect` and `connect_ex` fail whoever
    calls them, until the returned patcher is undone.

    Why: a test, or a fixture of any scope (a module-scoped one cannot use the
    function-scoped `site` at all), that drives an adapter without the fake site
    would otherwise go to the real network, and with an `.invalid` host get exactly
    the "unreachable" an error-path test expects: green for the wrong reason.

    Installed in `pytest_configure`, not in a fixture: autouse fixtures of the same
    scope start in alphabetical order, so a fixture would be preceded by any earlier
    name (`_cached_feed`), which would reach the real network. A hook has no such
    order. It is in place before collection and before any fixture of this session,
    and every test, fixture and module-level line collected under tests/ meets it. A
    test that uses `site` is unaffected: the site installs its own guard over this
    one for that test, and the test's `monkeypatch` puts this one back afterwards.
    Time is not touched (some tests sleep for real on purpose).

    One exemption, opt-in: while a test marked `@pytest.mark.loopback` runs its own
    call, `getaddrinfo("127.0.0.1", ...)` and `connect`/`connect_ex` to
    `("127.0.0.1", port)` go through. Nothing else does: not "localhost" (a name,
    looked up), not ::1 or any other 127.x address, not the test's fixtures of any
    scope (they are set up and torn down outside the call), not an unmarked test.
    Why: a few tests must prove against a real server what a mock transport bypasses
    (a watchdog, a deadline, proxy variables ignored), and they start that server on
    numeric loopback themselves. The exemption is process-wide, so during that call
    any thread may reach 127.0.0.1, and only 127.0.0.1.

    Known limits, measured:
    - an `xfail` test (not strict) that reaches the network ends XFAIL, not red;
    - on Windows `asyncio.run` fails under the block, because `socket.socketpair`
      goes through `socket.socket.connect` on loopback: a future test with an event
      loop will be red with a misleading message;
    - session autouse fixtures from plugins, or from a conftest ABOVE tests/, and
      code outside tests/, may run before this or outside it;
    - `--import-mode=importlib` is not supported and fails at collection;
    - only these three Python-level calls are covered (not `_socket`, subprocesses,
      UDP `sendto`, or `pytest.fail` raised in another thread).
    Tested by H7, and the exemption by H8, in tests/test_fakesite.py.
    """
    real = {"socket.getaddrinfo": socket.getaddrinfo,
            "socket.socket.connect": socket.socket.connect,
            "socket.socket.connect_ex": socket.socket.connect_ex}

    def refuse(what):
        original = real[what]

        def blocked(*args, **kwargs):
            if _LOOPBACK_CALL and _numeric_loopback(what, args, kwargs):
                return original(*args, **kwargs)
            pytest.fail(f"fakesite guard: the network was reached ({what}) outside "
                        f"the `site` fixture", pytrace=False)
        return blocked

    patcher = pytest.MonkeyPatch()
    patcher.setattr(socket, "getaddrinfo", refuse("socket.getaddrinfo"))
    patcher.setattr(socket.socket, "connect", refuse("socket.socket.connect"))
    patcher.setattr(socket.socket, "connect_ex", refuse("socket.socket.connect_ex"))
    return patcher


def _numeric_loopback(what, args, kwargs) -> bool:
    """Whether a blocked call names exactly `LOOPBACK_ADDRESS`, as the real call
    would receive it: the host of `getaddrinfo(host, ...)`, or the first item of the
    address tuple of `sock.connect(address)`."""
    if what == "socket.getaddrinfo":
        host = args[0] if args else kwargs.get("host")
    else:
        address = args[1] if len(args) > 1 else kwargs.get("address")
        host = address[0] if isinstance(address, tuple) and address else None
    return type(host) is str and host == LOOPBACK_ADDRESS


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "loopback: the test's own call may reach numeric 127.0.0.1 "
                   "through the network block in tests/conftest.py, and nothing else")
    global _NETWORK_BLOCK
    _NETWORK_BLOCK = _block_network()


def pytest_unconfigure(config):
    if _NETWORK_BLOCK is not None:
        _NETWORK_BLOCK.undo()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """Open the `loopback` exemption of the network block for the call of a marked
    test, and close it however the call ends. Also record the real time the call
    takes, which is what `fakesite.session` holds to the ceiling."""
    global _LOOPBACK_CALL
    _LOOPBACK_CALL = item.get_closest_marker("loopback") is not None
    fakesite = sys.modules.get("fakesite")
    if fakesite is not None:
        fakesite.call_began()
    try:
        return (yield)
    finally:
        _LOOPBACK_CALL = False
        if fakesite is not None:
            fakesite.call_ended()


# The one module allowed to install a site by hand: it tests the harness itself.
HARNESS_TESTS = os.path.normcase(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_fakesite.py"))


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    """For a test that asks for `site`: refuse anything but the fixture above, and
    check that what it produced is a site that is really installed.

    Before setup, on what pytest resolved (not on how a module spelled it): `site`
    must not be a parameter (`parametrize`, `pytest_generate_tests`); the fixture
    pytest chose must be `_site_session` (so not one from a test module, a sub-folder
    conftest, `name=`, a hand-built marker or a module `__getattr__`); `monkeypatch`
    must be pytest's own class. After setup, on the value the hook chain returned:
    it must be a `fakesite.Site` with every one of its patches in place at that
    moment. That catches a value that is not a site or a site that is not installed
    (a genuine `MonkeyPatch` with tampered methods, another conftest's hook answering
    with a bare `Site`). It does NOT catch another conftest's hook that answers with
    a real, installed site: that site's teardown checks never run, and only the
    teardown hook below sees it (as a site never checked).

    Out of reach: a wrapper that catches this hook's failure or rewrites reports; a
    hook that returns one value and puts another in `fixturedef.cached_result` (the
    test gets the second, this checks the first). Tests that do not use `site` pay
    one string comparison per fixture. Tested by H7 in tests/test_fakesite.py.
    """
    if fixturedef.argname != "site":
        return (yield)
    try:
        _guard_site(fixturedef, request)
    except (pytest.fail.Exception, Exception) as refusal:
        # Recorded the way pytest records a fixture that raised. Without it the
        # fixture is never marked set up, so its teardown is skipped and leaves its
        # finalizer behind: the next test using the same `site` then fails inside
        # pytest (`assert not self._finalizers`, pytest 9.2) for no reason of its own.
        fixturedef.cached_result = (None, fixturedef.cache_key(request),
                                    (refusal, refusal.__traceback__))
        raise
    value = yield
    _guard_site_value(request.node.nodeid, value)
    return value


def _guard_site(fixturedef, request) -> None:
    test = request.node.nodeid
    # `callspec` and `FixtureDef.func` are not in pytest's documented API. If either
    # goes away, the first leg goes quiet but the second still catches a direct
    # parameter (pytest serves it through a stand-in fixture), and a missing `func`
    # raises AttributeError: every test using `site` fails, none passes unguarded.
    callspec = getattr(request.node, "callspec", None)
    if callspec is not None and "site" in callspec.params:
        pytest.fail(f"fakesite guard: {test} parametrizes `site`; the fake site is the "
                    f"fixture in tests/conftest.py and nothing else", pytrace=False)
    if fixturedef.func is not _site_session:
        code = getattr(fixturedef.func, "__code__", None)
        where = (f"{code.co_filename}:{code.co_firstlineno}" if code
                 else repr(fixturedef.func))
        pytest.fail(f"fakesite guard: {test} gets `site` from {where}, not from "
                    f"tests/conftest.py; a `site` of its own skips the teardown checks",
                    pytrace=False)
    if type(request.getfixturevalue("monkeypatch")) is not pytest.MonkeyPatch:
        pytest.fail(f"fakesite guard: {test} overrides `monkeypatch`, so the fake site "
                    f"would be installed through something that may not install it",
                    pytrace=False)


def _guard_site_value(test: str, value) -> None:
    import fakesite

    if not isinstance(value, fakesite.Site):
        pytest.fail(f"fakesite guard: {test} was handed {type(value).__name__!r} as "
                    f"`site`, not a fakesite.Site", pytrace=False)
    missing = value.not_installed()
    if missing:
        pytest.fail(f"fakesite guard: {test} got a site that is not installed: "
                    f"{', '.join(missing)} not in place", pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """After every test: fail one with a fake site whose teardown checks never ran.

    Every installed site is recorded in `fakesite`, read here as
    `sys.modules["fakesite"]`; that is the only copy there can be, because the module
    refuses to load under any other name (`from tests import fakesite` fails at
    import). `fakesite.session` marks a site `checked` when it is resumed into its
    teardown. A site still unchecked after the test's own
    teardown was installed by hand (`fakesite.install`, `Site.install`), or came
    from a session generator that was never resumed (`next(fakesite.session(...))`
    in a test or in a hook answering for `site`): it had the fake network but no
    closed-world check and no ceiling. Only tests/test_fakesite.py may do that, on
    purpose. A test that installs nothing at all meets the network block
    (`_block_network`, installed in `pytest_configure`).

    Out of reach: deliberate tampering (setting `checked` by hand, draining the
    record with `fakesite.take_unchecked()`). Costs nothing until a module has
    imported `fakesite`.
    """
    try:
        return (yield)
    finally:
        _guard_unchecked(item)


def _guard_unchecked(item) -> None:
    fakesite = sys.modules.get("fakesite")
    if fakesite is None:
        return
    unchecked = fakesite.take_unchecked()
    if unchecked and os.path.normcase(str(item.path)) != HARNESS_TESTS:
        pytest.fail(f"fakesite guard: {item.nodeid} has a fake site whose teardown "
                    f"checks never ran (installed by hand, or a session left "
                    f"unfinished); ask for the `site` fixture instead", pytrace=False)
