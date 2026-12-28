"""A fake careers site, faked BELOW `Adapter.client()`.

Every test that drives a real adapter `fetch` goes through this, and it is built so
that a test cannot pass by accident. Four layers, none with an opt-out:

1. The HTTP boundary. `httpx.HTTPTransport.handle_request` is patched class-wide and
   handed to `httpx.MockTransport(site.handle)`. Nothing in `vedetta/` changes, and an
   adapter built anywhere (`run.poll`, the web Sample route) is reached as well.

2. Closed world. A site answers only the URLs it was told about, by exact URL. An
   unrouted URL, or a reply sequence that has run out, calls `pytest.fail` AT THE
   REQUEST and is recorded for `assert_clean()` at teardown. There is deliberately no
   way to allow one: a misspelled URL would otherwise answer 404, which this code base
   turns into `None` or "unreachable", which is what many tests expect to see.
   The one declared default is `robots.txt`, which answers 404 unless routed.

3. Only through `Adapter.client()`. The client `Adapter.client()` returns is tagged
   with a sentinel default header carrying a random per-site token; the site strips
   it before recording and fails any request that does not carry that exact token. A bare `httpx.Client` - even one that copies the
   User-Agent - is caught.

4. No network, no real time. `socket.getaddrinfo` and `socket.socket.connect` record
   and fail. `time.sleep` and `time.monotonic` are replaced TOGETHER by a `FakeClock`,
   so a loop that waits on `monotonic()` advances when it sleeps instead of spinning.

Each layer is proven able to fail by `tests/test_fakesite.py` and the mutants in
`tests/mutations/sitemap_fetch.toml`.
"""
from __future__ import annotations

# One copy only. The record of installed sites lives in this module, and the guard in
# tests/conftest.py reads it as `sys.modules["fakesite"]`. Imported under another
# name (`from tests import fakesite`, `import tests.fakesite`, as an IDE may write
# it), a second copy would keep its own record, which nothing reads: a site
# installed by hand there would pass unchecked.
if __name__ != "fakesite":
    raise ImportError(f"fakesite must be imported as `import fakesite`, not as "
                      f"{__name__!r}: a second copy of the module would escape the "
                      f"guard in tests/conftest.py")

import secrets
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import pytest

from vedetta.adapters.base import Adapter

# The header the fixture puts on every client `Adapter.client()` returns. The site
# removes it before recording, so request-log assertions never see it.
SENTINEL = "x-fakesite-client"

# Real-time ceiling for one test using the `site` fixture, in seconds. Chosen, not
# measured; may be tightened after the suite's budget is measured, never removed. The
# precise detector of an escaped real sleep is a virtual-time gap, not this.
CEILING_SECONDS = 2.0

# Captured at import, before any test patches `time`.
_real_perf_counter = time.perf_counter

# Every site installed since the last `take_unchecked()`, in the one copy of this
# module. tests/conftest.py drains it after each test, to catch a site whose
# teardown checks never ran.
_INSTALLED: list["Site"] = []


@dataclass
class Reply:
    """One HTTP answer: status, body, headers.

    A `str` body is encoded as UTF-8, and when no content-type is given the reply
    says `text/html; charset=utf-8` explicitly.
    """
    status: int = 200
    body: str | bytes = ""
    headers: dict[str, str] = field(default_factory=dict)

    def response(self, request: httpx.Request) -> httpx.Response:
        content = self.body.encode("utf-8") if isinstance(self.body, str) else self.body
        headers = dict(self.headers)
        if not any(k.lower() == "content-type" for k in headers):
            headers["content-type"] = "text/html; charset=utf-8"
        return httpx.Response(self.status, headers=headers, content=content,
                              request=request)


@dataclass
class Raise:
    """A transport error instead of an answer, e.g. `Raise(httpx.ConnectError)`."""
    error: type[httpx.TransportError] = httpx.ConnectError

    def response(self, request: httpx.Request) -> httpx.Response:
        raise self.error(f"fakesite: simulated {self.error.__name__}", request=request)


@dataclass
class Hit:
    """One request as the site saw it, sentinel removed. `t` is virtual time."""
    method: str
    url: str
    headers: httpx.Headers
    t: float


def _key(url: str) -> str:
    # httpx's own canonical form, so "https://h.invalid" and "https://h.invalid/"
    # are the same route, exactly as they are the same request.
    return str(httpx.URL(url))


class FakeClock:
    """Virtual time. `sleep` advances it; `monotonic` reads it."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, float(seconds))

    def monotonic(self) -> float:
        return self.now

    def install(self, monkeypatch) -> None:
        # Together, never one without the other.
        monkeypatch.setattr(time, "sleep", self.sleep)
        monkeypatch.setattr(time, "monotonic", self.monotonic)


class Site:
    """Routes by exact URL; records every request; remembers every violation."""

    def __init__(self, clock: FakeClock | None = None,
                 robots: Reply | None = Reply(404, "Not Found")):
        self.clock = clock or FakeClock()
        self.token = secrets.token_hex(8)
        # Declared default: any `/robots.txt` that was not routed answers this.
        self.robots = robots
        self._routes: dict[str, tuple[str, Any]] = {}
        self.requests: list[Hit] = []
        self.violations: list[str] = []
        # Set by `session` only, when it REACHES its teardown checks (before running
        # them, so a site whose checks then fail still counts as checked). A site
        # installed by hand, or by a session generator never resumed, stays False.
        self.checked = False
        # (what, how to read it now, what install() put there)
        self._expected: list[tuple[str, Callable[[], object], object]] = []

    # -- routing -------------------------------------------------------------

    def route(self, url: str, status: int = 200, body: str | bytes = "",
              headers: dict[str, str] | None = None) -> None:
        """`url` answers the same reply every time it is asked."""
        self._routes[_key(url)] = ("always", Reply(status, body, dict(headers or {})))

    def sequence(self, url: str, *replies: Reply | Raise) -> None:
        """`url` answers these replies in order, once each; one more request fails."""
        self._routes[_key(url)] = ("sequence", deque(replies))

    def fail_transport(self, url: str,
                       error: type[httpx.TransportError] = httpx.ConnectError) -> None:
        """`url` raises a transport error every time it is asked."""
        self._routes[_key(url)] = ("always", Raise(error))

    def urls(self) -> list[str]:
        return [hit.url for hit in self.requests]

    # -- the handler ---------------------------------------------------------

    def _violate(self, message: str) -> None:
        self.violations.append(message)
        pytest.fail(f"fakesite: {message}", pytrace=False)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        tagged = request.headers.get(SENTINEL) == self.token
        self.requests.append(Hit(
            method=request.method,
            url=url,
            headers=httpx.Headers([(k, v) for k, v in request.headers.multi_items()
                                   if k.lower() != SENTINEL]),
            t=self.clock.now,
        ))
        if not tagged:
            self._violate(f"{request.method} {url} was not sent through "
                          f"Adapter.client() (sentinel header missing, or not "
                          f"this site's token)")
        entry = self._routes.get(_key(url))
        if entry is None:
            if request.url.path == "/robots.txt" and not request.url.query \
                    and self.robots is not None:
                return self.robots.response(request)
            self._violate(f"unrouted request: {request.method} {url}")
        kind, reply = entry
        if kind == "sequence":
            if not reply:
                self._violate(f"reply sequence exhausted: {request.method} {url}")
            reply = reply.popleft()
        return reply.response(request)

    # -- teardown ------------------------------------------------------------

    def assert_clean(self) -> None:
        """Fail if any request or connection broke the closed world."""
        if self.violations:
            raise AssertionError("fakesite violations:\n  " + "\n  ".join(self.violations))

    # -- installation --------------------------------------------------------

    def _install_transport(self, monkeypatch) -> None:
        mock = httpx.MockTransport(self.handle)

        def handle_request(transport, request):
            return mock.handle_request(request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
        self._expect(httpx.HTTPTransport, "handle_request", handle_request,
                     "httpx.HTTPTransport.handle_request")

    def _install_client_tag(self, monkeypatch) -> None:
        original: Callable[[Adapter], httpx.Client] = Adapter.__dict__["client"]
        token = self.token

        def client(adapter):
            made = original(adapter)
            made.headers[SENTINEL] = token
            return made

        monkeypatch.setattr(Adapter, "client", client)
        self._expect(Adapter, "client", client, "Adapter.client")

    def _install_socket_guard(self, monkeypatch) -> None:
        site = self

        def getaddrinfo(host, port, *args, **kwargs):
            site._violate(f"socket.getaddrinfo({host!r}, {port!r}) during a test")

        def connect(sock, address):
            site._violate(f"socket connect to {address!r} during a test")

        def connect_ex(sock, address):
            site._violate(f"socket connect_ex to {address!r} during a test")

        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        self._expect(socket, "getaddrinfo", getaddrinfo, "socket.getaddrinfo")
        self._expect(socket.socket, "connect", connect, "socket.socket.connect")
        self._expect(socket.socket, "connect_ex", connect_ex, "socket.socket.connect_ex")

    def install(self, monkeypatch) -> "Site":
        self._install_transport(monkeypatch)
        self._install_client_tag(monkeypatch)
        self._install_socket_guard(monkeypatch)
        self.clock.install(monkeypatch)
        # Bound methods: compared with ==, which matches the same function on the
        # same clock even though each attribute read makes a new bound object.
        self._expect(time, "sleep", self.clock.sleep, "time.sleep")
        self._expect(time, "monotonic", self.clock.monotonic, "time.monotonic")
        _INSTALLED.append(self)
        return self

    def not_installed(self) -> list[str]:
        """The patches this site put in place that are not in place now: never
        applied (a `monkeypatch` that did nothing), undone, or replaced since. A site
        whose install() never ran has nothing in place at all."""
        if not self._expected:
            return ["every patch (install() never ran)"]
        return [what for what, read, value in self._expected if read() != value]

    def _expect(self, owner, name: str, value, what: str) -> None:
        """Remember that `owner.name` must stay `value` while this site is in use."""
        self._expected.append((what, lambda: getattr(owner, name), value))


def install(monkeypatch, **kwargs) -> Site:
    """A new `Site` with all four layers installed; undone with `monkeypatch`."""
    return Site(**kwargs).install(monkeypatch)


def check_ceiling(elapsed: float, ceiling: float = CEILING_SECONDS) -> None:
    """Fail when a test took longer in real time than the ceiling allows."""
    if elapsed > ceiling:
        pytest.fail(f"fakesite: test took {elapsed:.2f}s of real time, over the "
                    f"{ceiling:.1f}s ceiling - something slept or waited for real",
                    pytrace=False)


# The two teardown checks as this module defines them. A test that swaps one out
# (on the class, on its site, or on this module) before teardown would disarm it for
# itself; `session` compares against these first.
_ASSERT_CLEAN = Site.assert_clean
_CHECK_CEILING = check_ceiling


def _assert_armed(target: Site) -> None:
    swapped = [name for name, now, real in (
        ("Site.assert_clean", Site.assert_clean, _ASSERT_CLEAN),
        ("fakesite.check_ceiling", check_ceiling, _CHECK_CEILING)) if now is not real]
    if "assert_clean" in vars(target):
        swapped.append("assert_clean on the site itself")
    if swapped:
        pytest.fail(f"fakesite: teardown checks replaced during the test: "
                    f"{', '.join(swapped)}", pytrace=False)


def _assert_installed(target: Site) -> None:
    missing = target.not_installed()
    if missing:
        pytest.fail(f"fakesite: the fake site is no longer installed, so part of the "
                    f"test may have run against the real world: {', '.join(missing)} "
                    f"undone or replaced during the test", pytrace=False)


def take_unchecked() -> list[Site]:
    """The sites installed since the last call whose teardown checks never ran, and
    forget them all."""
    found = [site for site in _INSTALLED if not site.checked]
    _INSTALLED.clear()
    return found


def real_time() -> float:
    return _real_perf_counter()


# The real-time span of the CALL phase of the test now running, set by the
# `pytest_runtest_call` hook in tests/conftest.py. The ceiling is about what a test
# body waits for, not about how long other fixtures took to set up or tear down, so
# `session` measures this span when it has one. It has its own clock so a test that
# swaps `_real_perf_counter` to drive `session` does not feed the hook.
_call_clock = _real_perf_counter
_CALL_SPAN: list[float | None] = [None, None]


def call_began() -> None:
    """Called when a test's call phase starts: forget the last span, open a new one."""
    _CALL_SPAN[:] = [_call_clock(), None]


def call_ended() -> None:
    """Called when a test's call phase ends: close the span."""
    if _CALL_SPAN[0] is not None:
        _CALL_SPAN[1] = _call_clock()


def session(monkeypatch, clock: Callable[[], float] = real_time):
    """The body of the `site` fixture, as a generator so a test can drive it.

    Installs a site, yields it, and on the way out runs BOTH teardown checks: the
    closed world, then the real-time ceiling. The ceiling runs even when the closed
    world check raises; when both fail, the ceiling's failure is raised with the
    violations attached as its context.

    Before either, two checks on the state AT TEARDOWN, not during the test: that
    `Site.assert_clean` and `check_ceiling` are still this module's own, and that
    each of the site's seven patches is still the one it installed. A patch replaced
    and put back before teardown (`monkeypatch.context()`, `mock.patch.object`, an
    undo followed by a manual restore) is not seen.

    Nothing here runs unless the generator is resumed past its `yield`: that is what
    marks the site `checked`, and tests/conftest.py fails a test whose site never got
    there. It sees every site because this module exists once, as `fakesite` (it
    refuses to load under another name). Deliberate tampering is out of reach: a
    test that empties
    `site.violations`, sets `checked` itself, or drains the record with
    `take_unchecked()` defeats these checks. `clock` is injectable only so that the
    ceiling can be tested without sleeping.

    The time counted against the ceiling is the test's own call phase when conftest
    has recorded one (`call_began`/`call_ended`): fixtures set up after `site`, or
    torn down before it, are not the test waiting. Without a recorded call phase (a
    generator driven by hand inside a test, a test whose call never ran) it is the
    time from here to teardown, as before.
    """
    started = clock()
    _CALL_SPAN[:] = [None, None]
    site = install(monkeypatch)
    yield site
    site.checked = True
    _assert_armed(site)
    _assert_installed(site)
    try:
        site.assert_clean()
    finally:
        began, ended = _CALL_SPAN
        _CALL_SPAN[:] = [None, None]
        check_ceiling(ended - began if began is not None and ended is not None
                      else clock() - started)
