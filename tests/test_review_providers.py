"""`review/providers.py`: the three dialects, and the four refusals that fail silently.

The happy path here is three mock transports and it is the cheap part. What these
tests are really for is the four things that would otherwise fail with a green suite
and no symptom at all:

* a **followed redirect** hands the key to whatever host the redirect names, and the
  request still succeeds;
* an **unredacted key** echoed in a server's 400 is stored in the database and shown
  on a page with no login in front of it;
* a **proxy variable honoured** sends every request, and the key, through a third
  party whose reply still parses;
* a **deadline that is not checked while streaming** never ends against a server that
  answers one byte at a time, because httpx's read timeout bounds the pause between
  two bytes and not the total. Measured before these tests were written: a server
  dripping one chunk every 0.3 s ran for 6.23 s against a 2.0 s read timeout with
  nothing raised. That is why `test_dripping_server_hits_our_deadline` exists beside
  the server that never answers: the never-answering one trips httpx's own
  `ReadTimeout`, so it stays green with the deadline loop deleted.

The tests marked `@pytest.mark.loopback` use a **real loopback server** rather than
`httpx.MockTransport`, because a mock transport bypasses the proxy machinery, the
clock and the watchdog alike; the marker is the one exemption from the network block
in tests/conftest.py, and it lets them reach numeric 127.0.0.1 and nothing else.

Every test passes `env=` explicitly. The key, the key file and the pin are read from
that mapping and never from the process environment, so a developer who has
`VEDETTA_AI_API_KEY` set in their shell does not change what these tests measure.
"""
from __future__ import annotations

import json
import os
import re
import socket
import struct
import threading
import time

import httpx
import pytest

from vedetta.review import prompt, providers, settings, verdict

# Obviously fake, and the repository is public.
FAKE_KEY = "sk-test-not-a-real-key"
SHORT_KEY = "k9"

CRITERIA = [
    {"id": "work", "weight": 3, "ask": "Is the day-to-day work the kind described?"},
    {"id": "level", "weight": 3, "ask": "Is it open to someone with my experience?"},
]
IDS = ("work", "level")
BRIEF = "Keeping production systems observable, on-call shared and sane."


def make_request(text="Observability work, hybrid, permanent.", limit=16000):
    advert = prompt.advert_block("Platform engineer", "Milano", text, "full-text",
                                 limit)
    return prompt.build(advert, BRIEF, CRITERIA)


def make_provider(**over):
    """A provider mapping shaped exactly as `review.settings` leaves it in `doc`."""
    base = {
        "dialect": "ollama",
        "url": "http://127.0.0.1:11434",
        "model": "a-model",
        "hosted": False,
        "context_tokens": 8192,
        "max_output_tokens": 900,
        "timeout_seconds": 30,
        "extra": {},
    }
    base.update(over)
    return base


# ---- seams -----------------------------------------------------------------------

def capturing(handler):
    """A `MockTransport` that records every request it is given, body included."""
    seen = []

    def inner(request):
        request.read()  # so `request.content` is available after the call
        seen.append(request)
        return handler(request)

    return httpx.MockTransport(inner), seen


def streamed(status=200, content=b"", headers=None):
    """A response whose body is an unconsumed stream, as a real one always is.

    `httpx.Response(200, content=b"...")` arrives already **consumed**, and
    `iter_raw()` - which `send` uses so that the deadline and the cap count the bytes
    on the wire - refuses a consumed stream. A mock that hands back loaded content is
    therefore not a faithful stand-in for a server, so every mock in this file is
    built here. An iterator passed through as `content` stays the caller's, which is
    what lets the cap test count the bytes it produces.
    """
    if isinstance(content, (bytes, str)):
        body = content.encode("utf-8") if isinstance(content, str) else content
        stream = iter([body])
    else:
        stream = content
    return httpx.Response(status, content=stream,
                          headers={"Content-Type": "application/json",
                                   **(headers or {})})


def answering(payload, status=200, headers=None):
    body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
    return lambda request: streamed(status, body, headers)


def resolver(*addresses):
    """A stand-in for `socket.getaddrinfo` answering with exactly these addresses."""
    calls = []

    def resolve(host, port):
        calls.append((host, port))
        out = []
        for address in addresses:
            if ":" in address:
                out.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                            (address, port, 0, 0)))
            else:
                out.append((socket.AF_INET, socket.SOCK_STREAM, 6, "",
                            (address, port)))
        return out

    resolve.calls = calls
    return resolve


def failing_resolver():
    def resolve(host, port):
        raise socket.gaierror(-2, "Name or service not known")
    return resolve


def ticking(step=1.0):
    """A clock that advances `step` seconds on every reading, for a deadline test."""
    state = {"now": 0.0}

    def clock():
        state["now"] += step
        return state["now"] - step

    return clock


# ---- replies, one per dialect ----------------------------------------------------

def ollama_reply(text='{"reference": "abc123"}', reason="stop"):
    return {"model": "a-model", "created_at": "2026-12-01T00:00:00Z",
            "message": {"role": "assistant", "content": text},
            "done": True, "done_reason": reason}


def openai_reply(text='{"reference": "abc123"}', reason="stop"):
    return {"id": "chatcmpl-1", "object": "chat.completion", "model": "a-model",
            "choices": [{"index": 0, "finish_reason": reason,
                         "message": {"role": "assistant", "content": text}}]}


def anthropic_reply(text='{"reference": "abc123"}', reason="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "a-model",
            "content": [{"type": "text", "text": text}], "stop_reason": reason}


# ---- a real loopback server, for what a mock transport cannot prove --------------

class RawServer:
    """A loopback server that answers with bytes a script decides, or not at all."""

    def __init__(self, script):
        self._script = script
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(5)
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def _serve(self):
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            try:
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._script(connection)
            except OSError:
                pass
            finally:
                try:
                    connection.close()
                except OSError:
                    pass

    def close(self):
        try:
            self._socket.close()
        except OSError:
            pass


def read_request(connection):
    """Read the whole request, headers and body, before answering.

    Not a nicety: closing a socket that still has unread received data makes Windows
    answer with RST, which the client reports as a `ReadError` - so a server that
    only recv()s once turns a perfectly good 200 into `unreachable`, and the test
    that was measuring the proxy variables would be measuring that instead.
    """
    data = b""
    while b"\r\n\r\n" not in data:
        part = connection.recv(65536)
        if not part:
            return data
        data += part
    head, _, rest = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1].strip())
    while len(rest) < length:
        part = connection.recv(65536)
        if not part:
            break
        rest += part
    return data


def closed_port():
    """A loopback port with nothing listening on it, for the proxy variables."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


# ---- the three dialects, exactly -------------------------------------------------

def test_ollama_request_and_answer():
    """Method, path, headers and body exactly as specified; a 200 gives the text."""
    request = make_request()
    transport, seen = capturing(answering(ollama_reply("the answer")))
    result = providers.send(make_provider(), request, ids=IDS, env={},
                            transport=transport)

    assert len(seen) == 1
    sent = seen[0]
    assert sent.method == "POST"
    assert str(sent.url) == "http://127.0.0.1:11434/api/chat"
    # `.get`, not `[...]`, throughout these tests: a missing header must fail with
    # an assertion that states the fact, not with a KeyError raised on the way to
    # it from inside httpx.
    assert sent.headers.get("user-agent") == providers.USER_AGENT
    assert sent.headers.get("accept") == "application/json"
    assert sent.headers.get("content-type") == "application/json"
    assert json.loads(sent.content) == {
        "model": "a-model",
        "stream": False,
        "messages": [{"role": "system", "content": request.system},
                     {"role": "user", "content": request.user}],
        "format": providers.answer_schema(IDS),
        "options": {"num_ctx": 8192, "num_predict": 900, "temperature": 0},
    }
    assert isinstance(result, providers.Answer)
    assert (result.text, result.stopped, result.cut_off, result.capped,
            result.status) == ("the answer", "stop", False, False, 200)
    assert result.seconds >= 0


def test_ollama_format_is_json_without_ids():
    """`format` is the string "json" when there are no ids to build a schema from."""
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(), make_request(), env={}, transport=transport)
    assert json.loads(seen[0].content)["format"] == "json"


def test_openai_request_and_answer():
    request = make_request()
    transport, seen = capturing(answering(openai_reply("the answer")))
    result = providers.send(make_provider(dialect="openai"), request, ids=IDS, env={},
                            transport=transport)

    sent = seen[0]
    assert sent.method == "POST"
    assert str(sent.url) == "http://127.0.0.1:11434/chat/completions"
    assert json.loads(sent.content) == {
        "model": "a-model",
        "stream": False,
        "messages": [{"role": "system", "content": request.system},
                     {"role": "user", "content": request.user}],
        "max_tokens": 900,
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    assert isinstance(result, providers.Answer)
    assert result.text == "the answer"


def test_anthropic_request_and_answer():
    """The system message is a field of its own, and every text part is read, in
    order: indexing `content[0]` would take a thinking block for the answer."""
    request = make_request()
    reply = {"content": [{"type": "thinking", "thinking": "hmm"},
                         {"type": "text", "text": "first "},
                         {"type": "text", "text": "second"}],
             "stop_reason": "end_turn"}
    transport, seen = capturing(answering(reply))
    result = providers.send(make_provider(dialect="anthropic",
                                          url="https://127.0.0.1:8443", hosted=True),
                            request, ids=IDS, env={}, transport=transport)

    sent = seen[0]
    assert str(sent.url) == "https://127.0.0.1:8443/v1/messages"
    assert sent.headers.get("anthropic-version") == providers.ANTHROPIC_VERSION
    assert json.loads(sent.content) == {
        "model": "a-model",
        "system": request.system,
        "messages": [{"role": "user", "content": request.user}],
        "max_tokens": 900,
        "temperature": 0,
    }
    assert isinstance(result, providers.Answer)
    assert result.text == "first second"


def test_the_url_path_is_kept():
    """`http://h/v1` with the openai dialect is `http://h/v1/chat/completions`: the
    reader who wrote the `/v1` expects it to survive. A trailing / is not doubled."""
    transport, seen = capturing(answering(openai_reply()))
    providers.send(make_provider(dialect="openai", url="http://127.0.0.1:9/v1/"),
                   make_request(), env={}, transport=transport)
    assert str(seen[0].url) == "http://127.0.0.1:9/v1/chat/completions"


# ---- the one test that is about the module rather than a branch ------------------

def test_only_system_and_user_leave_the_machine():
    """G7 at the only place text actually leaves the machine.

    The advert is cut so that `advert.uncut` differs from `advert.block`, and the
    part that was cut away carries a sentinel. The body must hold `request.system`
    and `request.user` and nothing else of the request: not the uncut advert, not
    any of the three hashes.
    """
    text = "Observability work. " + "filler " * 10 + "SENTINEL-CUT-AWAY-NOT-SENT"
    request = make_request(text=text, limit=60)
    assert request.advert.cut and "SENTINEL" not in request.advert.block
    assert "SENTINEL" in request.advert.uncut

    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(), request, ids=IDS, env={}, transport=transport)

    body = seen[0].content.decode("utf-8")
    assert "SENTINEL" not in body
    for secret in (request.asked_hash, request.input_hash, request.uncut_hash):
        assert secret not in body
    messages = json.loads(body)["messages"]
    assert [part["content"] for part in messages] == [request.system, request.user]


# ---- the deadline, twice ---------------------------------------------------------

@pytest.mark.loopback
def test_server_that_never_answers_is_a_timeout():
    """A loopback server that accepts and says nothing.

    This one is tripped by httpx's own read timeout, which is why it is not enough
    on its own - see the dripping test below.
    """
    def silence(connection):
        read_request(connection)
        time.sleep(2.0)

    server = RawServer(silence)
    try:
        result = providers.send(make_provider(url=server.url, timeout_seconds=0.5),
                                make_request(), env={})
    finally:
        server.close()
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "timeout"
    assert "timeout_seconds" in result.error
    assert result.seconds < 2.0


@pytest.mark.loopback
def test_dripping_server_hits_our_deadline():
    """The one test that kills "delete the deadline check inside the streaming loop".

    Each gap is 0.25 s, well under the 0.8 s read timeout, so httpx raises nothing;
    the whole drip would take about 3 s. Our own deadline must end it at about 0.8 s,
    and `seconds` must say so rather than reporting the drip's full length.
    """
    payload = json.dumps(ollama_reply("x" * 900)).encode("utf-8")
    assert len(payload) < providers.MAX_REPLY_BYTES  # the cap must not do this job

    def drip(connection):
        read_request(connection)
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                           b"Content-Length: " + str(len(payload)).encode() +
                           b"\r\n\r\n")
        step = max(1, len(payload) // 12)
        for index in range(0, len(payload), step):
            time.sleep(0.25)
            connection.sendall(payload[index:index + step])

    server = RawServer(drip)
    try:
        started = time.monotonic()
        result = providers.send(make_provider(url=server.url, timeout_seconds=0.8),
                                make_request(), env={})
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert isinstance(result, providers.Refusal), f"got {result}"
    assert result.outcome == "timeout"
    assert result.status == 200  # the headers arrived; the body never finished
    assert 0.5 <= result.seconds < 2.0, result.seconds
    assert elapsed < 2.5, elapsed


def test_deadline_is_checked_on_every_chunk_with_an_injected_clock():
    """The same guarantee, deterministically: an injected clock that cannot be slow.

    The clock advances a second per reading and the budget is two seconds, so the
    deadline falls inside the loop over chunks and not before it.
    """
    chunks = [b'{"message": {"content": "', b'the answer', b'"}}']
    transport = httpx.MockTransport(
        lambda request: streamed(200, content=iter(chunks)))
    result = providers.send(make_provider(timeout_seconds=2), make_request(), env={},
                            transport=transport, clock=ticking(1.0))
    assert isinstance(result, providers.Refusal), f"got {result}"
    assert result.outcome == "timeout"


# ---- the redirect ----------------------------------------------------------------

def test_a_redirect_is_not_followed():
    """A 302 is `misconfigured`, the transport saw exactly one request, and the
    message does not repeat where the server wanted to send us."""
    transport, seen = capturing(lambda request: streamed(
        302, headers={"Location": "http://somewhere-else.invalid/api/chat"}))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert len(seen) == 1
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert result.status == 302
    assert "redirect" in result.error
    assert "somewhere-else" not in result.error


# ---- the proxy variables ---------------------------------------------------------

@pytest.mark.loopback
def test_proxy_variables_are_ignored(monkeypatch):
    """`trust_env=False`, proved against a real server and a real proxy variable.

    A `MockTransport` cannot prove this: it bypasses the proxy machinery entirely.
    Measured while writing this: with these variables set, `trust_env=False` gives
    200 and `trust_env=True` gives ConnectError (WinError 10061), and httpx does not
    exempt 127.0.0.1 from a configured proxy.
    """
    def answer(connection):
        read_request(connection)
        payload = json.dumps(ollama_reply("the answer")).encode("utf-8")
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                           b"Content-Length: " + str(len(payload)).encode() +
                           b"\r\n\r\n" + payload)

    dead = f"http://127.0.0.1:{closed_port()}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                 "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, dead)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    server = RawServer(answer)
    try:
        result = providers.send(make_provider(url=server.url, timeout_seconds=5),
                                make_request(), env={})
    finally:
        server.close()
    assert isinstance(result, providers.Answer), f"got {result}"
    assert result.text == "the answer"


# ---- redaction -------------------------------------------------------------------

def test_a_key_echoed_in_an_error_body_is_redacted():
    """The stored error is shown on a page with no login: the key cannot be in it."""
    def echo(request):
        return streamed(
            400, content=json.dumps({"error": "bad request",
                                     "received": request.headers.get("authorization"),
                                     "body": request.content.decode("utf-8")}))

    transport, seen = capturing(echo)
    result = providers.send(
        make_provider(), make_request(), env={"VEDETTA_AI_API_KEY": FAKE_KEY,
                                              "VEDETTA_AI_API_HOST": "127.0.0.1"},
        transport=transport)
    assert len(seen) == 1
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert FAKE_KEY not in result.error
    assert providers.REDACTED in result.error
    # Nothing else on the Refusal carries it either.
    assert FAKE_KEY not in repr(result)


def test_a_short_key_is_redacted_too():
    transport, _ = capturing(lambda request: streamed(
        400, content=f"no such key: {SHORT_KEY}"))
    result = providers.send(
        make_provider(), make_request(), env={"VEDETTA_AI_API_KEY": SHORT_KEY,
                                              "VEDETTA_AI_API_HOST": "127.0.0.1"},
        transport=transport)
    assert SHORT_KEY not in result.error
    assert providers.REDACTED in result.error


def test_a_key_from_a_file_is_redacted_with_its_whole_contents(tmp_path):
    """Both exact strings are secrets: the key, and the file's contents as read.

    A file written with a trailing newline gives a key that is not the file's text,
    and a server could echo either.
    """
    path = tmp_path / "key"
    path.write_text(FAKE_KEY + "\n", encoding="utf-8")
    transport, _ = capturing(lambda request: streamed(
        400, content="rejected: " + request.headers.get("authorization", "")))
    result = providers.send(
        make_provider(), make_request(),
        env={"VEDETTA_AI_API_KEY_FILE": str(path),
             "VEDETTA_AI_API_HOST": "127.0.0.1"},
        transport=transport)
    assert FAKE_KEY not in result.error
    assert providers.REDACTED in result.error


def test_an_unreadable_key_file_names_the_variable_not_its_contents(tmp_path):
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(
        make_provider(), make_request(),
        env={"VEDETTA_AI_API_KEY_FILE": str(tmp_path / "absent")},
        transport=transport)
    assert seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert "VEDETTA_AI_API_KEY_FILE" in result.error


def test_a_key_file_that_is_not_text_is_misconfigured(tmp_path):
    path = tmp_path / "key.bin"
    path.write_bytes(b"\xff\xfe\x00binary")
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(), make_request(),
                            env={"VEDETTA_AI_API_KEY_FILE": str(path)},
                            transport=transport)
    assert seen == []
    assert result.outcome == "misconfigured"
    assert "UTF-8" in result.error


# ---- the host pin ----------------------------------------------------------------

@pytest.mark.parametrize("pinned", [None, "", "other-host.invalid", "127.0.0.2"])
def test_a_key_with_a_mismatched_host_sends_nothing(pinned):
    """Unset, empty or different: nothing is sent at all, and the transport is never
    called. Not "send it without the key" - the endpoint needs one, so a keyless
    request would fail anyway, and the point of the pin is that editing the URL in a
    browser with no login cannot move the key."""
    env = {"VEDETTA_AI_API_KEY": FAKE_KEY}
    if pinned is not None:
        env["VEDETTA_AI_API_HOST"] = pinned
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(), make_request(), env=env,
                            transport=transport)
    assert seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert "VEDETTA_AI_API_HOST" in result.error
    assert "127.0.0.1" in result.error  # the configured host, which is not a secret
    assert FAKE_KEY not in result.error


def test_the_pin_ignores_the_port_and_the_case():
    """A port is not a trust boundary; a host is. Both sides reduce to the host."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(
        make_provider(url="http://Model.Example.Invalid:11434"), make_request(),
        env={"VEDETTA_AI_API_KEY": FAKE_KEY,
             "VEDETTA_AI_API_HOST": "model.example.invalid:443"},
        transport=transport, resolve=resolver("192.168.200.9"))
    assert isinstance(result, providers.Answer), f"got {result}"
    assert seen[0].headers.get("authorization") == f"Bearer {FAKE_KEY}"


# ---- which header the key goes in ------------------------------------------------

def test_the_anthropic_key_is_x_api_key_and_never_authorization():
    transport, seen = capturing(answering(anthropic_reply()))
    providers.send(make_provider(dialect="anthropic", url="https://host.invalid",
                                 hosted=True),
                   make_request(),
                   env={"VEDETTA_AI_API_KEY": FAKE_KEY,
                        "VEDETTA_AI_API_HOST": "host.invalid"},
                   transport=transport)
    sent = seen[0]
    assert sent.headers.get("x-api-key") == FAKE_KEY
    assert sent.headers.get("authorization") is None
    assert sent.headers.get("anthropic-version") == providers.ANTHROPIC_VERSION


@pytest.mark.parametrize("dialect", ["ollama", "openai"])
def test_the_other_keys_are_bearer_and_never_x_api_key(dialect):
    """Including ollama: an Ollama behind an authenticating proxy is a real setup,
    and the pin is what bounds where the key may go."""
    transport, seen = capturing(answering(
        ollama_reply() if dialect == "ollama" else openai_reply()))
    providers.send(make_provider(dialect=dialect), make_request(),
                   env={"VEDETTA_AI_API_KEY": FAKE_KEY,
                        "VEDETTA_AI_API_HOST": "127.0.0.1"},
                   transport=transport)
    sent = seen[0]
    assert sent.headers.get("authorization") == f"Bearer {FAKE_KEY}"
    assert sent.headers.get("x-api-key") is None


@pytest.mark.parametrize("dialect", ["ollama", "openai", "anthropic"])
def test_with_no_key_neither_header_is_present(dialect):
    """Not an empty one: no header at all."""
    replies = {"ollama": ollama_reply(), "openai": openai_reply(),
               "anthropic": anthropic_reply()}
    transport, seen = capturing(answering(replies[dialect]))
    providers.send(make_provider(dialect=dialect, url="https://host.invalid",
                                 hosted=True),
                   make_request(), env={}, transport=transport)
    sent = seen[0]
    assert sent.headers.get("authorization") is None
    assert sent.headers.get("x-api-key") is None


# ---- the local-only check --------------------------------------------------------

@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700::1111"])
def test_hosted_false_with_a_public_address_sends_nothing(address):
    """The transport is never called, and the message carries the stated limit."""
    transport, seen = capturing(answering(ollama_reply()))
    resolve = resolver(address)
    result = providers.send(make_provider(url="http://model.invalid:11434"),
                            make_request(), env={}, transport=transport,
                            resolve=resolve)
    assert seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert providers.LOCAL_ONLY_LIMIT in result.error
    assert address in result.error
    assert resolve.calls == [("model.invalid", 11434)]


def test_any_public_address_among_several_is_enough_to_refuse():
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(url="http://model.invalid"),
                            make_request(), env={}, transport=transport,
                            resolve=resolver("192.168.123.45", "8.8.8.8"))
    assert seen == []
    assert result.outcome == "misconfigured"
    assert providers.LOCAL_ONLY_LIMIT in result.error


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.12.34.56", "192.168.98.76", "172.16.54.32",
    # 100.64/10 is the CGNAT range a tailnet uses: `is_global` is False for it but
    # `is_private` is False too, so a check written as "must be private" would refuse
    # the very network this feature is meant to reach.
    "100.101.102.103", "100.64.0.1",
    "::1", "fd00::1", "fe80::1",
])
def test_hosted_false_accepts_every_address_that_is_not_public(address):
    transport, seen = capturing(answering(ollama_reply("the answer")))
    result = providers.send(make_provider(url="http://model.invalid"), make_request(),
                            env={}, transport=transport, resolve=resolver(address))
    assert isinstance(result, providers.Answer), f"{address}: got {result}"
    assert len(seen) == 1


@pytest.mark.parametrize("url,sent", [
    ("http://127.0.0.1:11434", True),
    ("http://[::1]:11434", True),
    ("http://8.8.8.8:11434", False),
    ("http://[2606:4700::1111]:443", False),
])
def test_a_literal_address_in_the_url_is_checked_without_resolving(url, sent):
    def resolve(host, port):
        raise AssertionError("a literal address must not be looked up")

    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(url=url), make_request(), env={},
                            transport=transport, resolve=resolve)
    assert bool(seen) is sent
    assert isinstance(result, providers.Answer) is sent


def test_a_name_that_does_not_resolve_is_unreachable():
    """Unreachable, not misconfigured: it consumes no attempt and it is the
    endpoint's fault, not the configuration's."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(url="http://model.invalid"), make_request(),
                            env={}, transport=transport, resolve=failing_resolver())
    assert seen == []
    assert result.outcome == "unreachable"


def test_hosted_true_does_not_resolve_at_all():
    """The check belongs to `hosted: false`. A hosted service is global on purpose."""
    def resolve(host, port):
        raise AssertionError("hosted: true must not be address-checked")

    transport, seen = capturing(answering(anthropic_reply()))
    result = providers.send(
        make_provider(dialect="anthropic", url="https://api.host.invalid",
                      hosted=True),
        make_request(), env={}, transport=transport, resolve=resolve)
    assert isinstance(result, providers.Answer)
    assert len(seen) == 1


# ---- the cap ---------------------------------------------------------------------

def test_a_reply_over_the_cap_is_capped_and_no_more_than_the_cap_is_read():
    """The bytes are counted by the generator that produces them.

    The overshoot allowed is one chunk: reading stops at the first chunk that takes
    the buffer past the cap, which is also why a body of exactly `MAX_REPLY_BYTES` is
    not reported as capped.
    """
    payload = json.dumps(ollama_reply("x" * 40000)).encode("utf-8")
    # Deliberately a fixed size and not a multiple of `MAX_REPLY_BYTES`: a payload
    # measured against the cap grows with it, and then raising the cap would leave
    # this test green. The number itself is pinned by the test below.
    assert len(payload) > 32768
    chunk = 256
    produced = {"bytes": 0}

    def stream():
        for index in range(0, len(payload), chunk):
            part = payload[index:index + chunk]
            produced["bytes"] += len(part)
            yield part

    transport = httpx.MockTransport(
        lambda request: streamed(200, content=stream()))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert isinstance(result, providers.Answer), f"got {result}"
    assert (result.capped, result.cut_off, result.text, result.stopped) == \
        (True, True, "", "")
    assert result.status == 200
    assert produced["bytes"] <= providers.MAX_REPLY_BYTES + chunk, produced


def test_the_cap_is_the_measured_number():
    """8,192 bytes, and the number is not arbitrary.

    The parser's `prompt._objects` is quadratic in the number of `{` in a reply:
    re-measured on 2026-12-01, 2,000 of them cost 0.078 s, 8,192 cost 1.32 s and
    32,000 cost 132 s. One reply at the cap costs a range, not a number: about 1.3 s
    as the first in a fresh process, about 8.3 s from the third onwards in a
    long-lived one. The interface lives for days, so the high end is the one a reader
    suffers. Raising this is a decision about how long a hostile server may stall the
    interface for, which is why it is pinned here rather than left to drift. (The
    bound first proposed was 1 MB; ADR-0018 A4 records the measurements and why it
    is 8,192 bytes instead.)
    """
    assert providers.MAX_REPLY_BYTES == 8192


def test_a_reply_under_the_cap_is_not_capped():
    transport, _ = capturing(answering(ollama_reply("x" * 1000)))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert result.capped is False
    assert result.cut_off is False
    assert len(result.text) == 1000


# ---- the configuration that cannot fit the cap -----------------------------------

def test_max_output_tokens_that_cannot_fit_the_cap_is_refused_before_sending():
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(max_output_tokens=4000), make_request(),
                            env={}, transport=transport)
    assert seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert "max_output_tokens" in result.error
    assert "2560" in result.error  # the number the operator must come down to


@pytest.mark.parametrize("tokens,refused", [(2560, False), (2561, True)])
def test_the_cap_check_bites_exactly_where_the_arithmetic_says(tokens, refused):
    """2,560 x 3 + 512 = 8,192, which is the cap exactly; one more token is over."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(max_output_tokens=tokens), make_request(),
                            env={}, transport=transport)
    assert isinstance(result, providers.Refusal) is refused
    assert (seen == []) is refused


def test_max_output_tokens_is_sent_as_configured():
    transport, seen = capturing(answering(openai_reply()))
    providers.send(make_provider(dialect="openai", max_output_tokens=1200),
                   make_request(), env={}, transport=transport)
    assert json.loads(seen[0].content)["max_tokens"] == 1200


# ---- `extra` ---------------------------------------------------------------------

def test_extra_adds_a_key_as_written():
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(extra={"keep_alive": "30m", "seed": 7}),
                   make_request(), env={}, transport=transport)
    body = json.loads(seen[0].content)
    assert body["keep_alive"] == "30m"
    assert body["seed"] == 7


def test_extra_with_null_removes_a_key():
    """Which is what lets a reader work around a server that rejects a parameter we
    send, without a code change."""
    transport, seen = capturing(answering(openai_reply()))
    providers.send(make_provider(dialect="openai",
                                 extra={"response_format": None, "temperature": None}),
                   make_request(), env={}, transport=transport)
    body = json.loads(seen[0].content)
    assert "response_format" not in body
    assert "temperature" not in body
    assert body["max_tokens"] == 900


def test_extra_options_keeps_num_ctx():
    """Explicit removal is honoured, silent loss is not: a reader who adds a
    parameter under `options` did not mean to stop declaring the context, and layer 1
    of the truncation defence depends on that declaration."""
    extra = {"options": {"temperature": 0.2}}
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(extra=extra), make_request(), env={},
                   transport=transport)
    options = json.loads(seen[0].content)["options"]
    assert options == {"temperature": 0.2, "num_ctx": 8192}
    # And the operator's own document was not edited on the way past.
    assert extra == {"options": {"temperature": 0.2}}


def test_extra_options_null_removes_options_entirely():
    """Honoured exactly as written: this one is explicit, so nothing is put back."""
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(extra={"options": None}), make_request(), env={},
                   transport=transport)
    assert "options" not in json.loads(seen[0].content)


def test_a_num_ctx_written_in_extra_options_wins():
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(extra={"options": {"num_ctx": 4096}}),
                   make_request(), env={}, transport=transport)
    assert json.loads(seen[0].content)["options"] == {"num_ctx": 4096}


def test_num_ctx_is_omitted_when_context_tokens_is_absent():
    """No default is invented for it: a wrong `num_ctx` silently truncates, which is
    the whole reason layer 1 exists. `settings.problems` refuses `enabled: true`
    without it."""
    provider = make_provider()
    del provider["context_tokens"]
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(provider, make_request(), env={}, transport=transport)
    assert json.loads(seen[0].content)["options"] == {"num_predict": 900,
                                                      "temperature": 0}


def test_extra_that_cannot_be_written_as_json_is_misconfigured():
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(extra={"when": object()}), make_request(),
                            env={}, transport=transport)
    assert seen == []
    assert result.outcome == "misconfigured"
    assert "provider.extra" in result.error


# ---- the stop reasons ------------------------------------------------------------

@pytest.mark.parametrize("dialect,reply,normal,length", [
    ("ollama", ollama_reply, "stop", "length"),
    ("openai", openai_reply, "stop", "length"),
    ("anthropic", anthropic_reply, "end_turn", "max_tokens"),
])
def test_cut_off_follows_each_dialects_own_length_signal(dialect, reply, normal,
                                                         length):
    for reason, expected in ((normal, False), (length, True)):
        transport, _ = capturing(answering(reply("the answer", reason)))
        result = providers.send(
            make_provider(dialect=dialect, url="https://host.invalid", hosted=True),
            make_request(), env={}, transport=transport)
        assert isinstance(result, providers.Answer), f"{dialect}: got {result}"
        assert result.cut_off is expected, (dialect, reason)
        assert result.stopped == reason  # the server's own word, verbatim


def test_an_absent_stop_reason_is_an_empty_string():
    reply = ollama_reply()
    del reply["done_reason"]
    transport, _ = capturing(answering(reply))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert result.stopped == ""
    assert result.cut_off is False


def test_an_empty_answer_is_still_an_answer():
    """Absent text is the wrong dialect; empty text is a reply with nothing in it,
    and the server's stop reason is what tells the worker which."""
    transport, _ = capturing(answering(ollama_reply("", "length")))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert isinstance(result, providers.Answer)
    assert (result.text, result.stopped, result.cut_off) == ("", "length", True)


# ---- the outcome table -----------------------------------------------------------

@pytest.mark.parametrize("status,outcome", [
    (429, "busy"), (503, "busy"),
    (500, "refused"), (502, "refused"), (504, "refused"),
    (400, "misconfigured"), (401, "misconfigured"), (403, "misconfigured"),
    (404, "misconfigured"), (422, "misconfigured"),
    (301, "misconfigured"), (302, "misconfigured"), (307, "misconfigured"),
])
def test_every_status_maps_as_the_table_says(status, outcome):
    transport, _ = capturing(lambda request: streamed(status, content="{}"))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert isinstance(result, providers.Refusal)
    assert result.outcome == outcome
    assert result.status == status


@pytest.mark.parametrize("header,expected", [
    ("12", 12.0), ("0", 0.0), ("soon", None), ("-5", None), ("999999", None),
    (None, None),
])
def test_retry_after_is_read_when_it_is_sane(header, expected):
    headers = {} if header is None else {"Retry-After": header}
    transport, _ = capturing(lambda request: streamed(429, content="{}",
                                                            headers=headers))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert result.outcome == "busy"
    assert result.retry_after == expected


def test_a_200_that_is_not_json_names_the_configured_dialect():
    transport, _ = capturing(lambda request: streamed(
        200, content="<html>Ollama is running</html>"))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert result.outcome == "misconfigured"
    assert "dialect" in result.error and "ollama" in result.error


def test_a_200_of_another_dialects_shape_names_the_configured_dialect():
    """The one mistake the example configuration warns about in these words: the
    server answered perfectly well, in a shape this dialect does not read."""
    transport, _ = capturing(answering(openai_reply("the answer")))
    result = providers.send(make_provider(dialect="ollama"), make_request(), env={},
                            transport=transport)
    assert result.outcome == "misconfigured"
    assert "'ollama'" in result.error


@pytest.mark.parametrize("exception,outcome", [
    (httpx.ConnectError("refused"), "unreachable"),
    (httpx.ReadError("reset"), "unreachable"),
    (httpx.RemoteProtocolError("bad framing"), "unreachable"),
    # A connect or pool timeout is the ENDPOINT's failure, not the posting's, although
    # `timeout` is the obvious reading of both. A tailnet node that is off drops the
    # SYN, which is exactly a connect timeout: three of those would spend the
    # posting's attempts and lose it for ever on the automatic path.
    (httpx.ConnectTimeout("too slow"), "unreachable"),
    (httpx.PoolTimeout("no connection free"), "unreachable"),
    (httpx.ReadTimeout("too slow"), "timeout"),
    (httpx.WriteTimeout("too slow"), "timeout"),
])
def test_what_the_transport_raises_maps_as_the_table_says(exception, outcome):
    def raiser(request):
        raise exception

    result = providers.send(make_provider(), make_request(), env={},
                            transport=httpx.MockTransport(raiser))
    assert isinstance(result, providers.Refusal)
    assert result.outcome == outcome
    assert result.status is None


def test_a_transport_exception_cannot_carry_the_key_into_the_error():
    def raiser(request):
        raise httpx.ConnectError(
            f"failed sending Authorization: Bearer {FAKE_KEY}")

    result = providers.send(
        make_provider(), make_request(),
        env={"VEDETTA_AI_API_KEY": FAKE_KEY, "VEDETTA_AI_API_HOST": "127.0.0.1"},
        transport=httpx.MockTransport(raiser))
    assert result.outcome == "unreachable"
    assert FAKE_KEY not in result.error
    assert providers.REDACTED in result.error


@pytest.mark.parametrize("over,fragment", [
    ({"dialect": "gemini"}, "provider.dialect"),
    ({"dialect": None}, "provider.dialect"),
    ({"url": ""}, "provider.url"),
    ({"url": 7}, "provider.url"),
    ({"url": "ftp://127.0.0.1/"}, "provider.url"),
    ({"url": "not-an-address"}, "provider.url"),
    ({"url": "http://reader:secret@127.0.0.1:11434"}, "user name or password"),
    ({"model": ""}, "provider.model"),
    ({"model": None}, "provider.model"),
    ({"hosted": "false"}, "provider.hosted"),
    ({"hosted": None}, "provider.hosted"),
    ({"url": "http://api.host.invalid", "hosted": True}, "unencrypted"),
])
def test_a_configuration_that_cannot_be_used_sends_nothing(over, fragment):
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(**over), make_request(), env={},
                            transport=transport)
    assert seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert fragment in result.error


def test_a_url_with_a_password_is_never_repeated_in_the_message():
    """It is read from a file edited in a browser with no login in front of it."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(
        make_provider(url="http://reader:s3cr3t-not-real@127.0.0.1:11434"),
        make_request(), env={}, transport=transport)
    assert seen == []
    assert "s3cr3t-not-real" not in result.error
    assert "reader" not in result.error


def test_a_provider_that_is_not_a_mapping_is_misconfigured():
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send("provider", make_request(), env={}, transport=transport)
    assert seen == []
    assert result.outcome == "misconfigured"


def test_every_refusal_is_one_line():
    """`Refusal.error` is stored and shown on a page: it is promised to be one line,
    whatever a server sent."""
    transport, _ = capturing(lambda request: streamed(
        400, content="line one\nline two\r\n\tline three"))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert "\n" not in result.error and "\r" not in result.error
    assert "line one line two line three" in result.error


def test_a_request_that_is_not_a_request_raises():
    """The one thing `send` raises for: a programming error on our side."""
    transport, seen = capturing(answering(ollama_reply()))
    with pytest.raises(TypeError):
        providers.send(make_provider(), {"system": "s", "user": "u"}, env={},
                       transport=transport)
    assert seen == []


# ---- the schema, and the parser it must agree with -------------------------------

def _instance(schema, reference):
    """The smallest object satisfying `schema`, built by reading the schema itself.

    Derived rather than written out, so that this test measures the schema and not a
    copy of what the schema was meant to be.
    """
    out = {}
    for name, sub in schema["properties"].items():
        if sub.get("type") == "object":
            out[name] = _instance(sub, reference)
        elif "enum" in sub:
            out[name] = sub["enum"][0]
        elif name == "reference":
            out[name] = reference
        else:
            out[name] = "two words"
    return out


def test_the_schema_describes_the_answer_the_instructions_ask_for():
    schema = providers.answer_schema(IDS)
    assert schema["required"] == ["reference", "marks"]
    assert schema["additionalProperties"] is False
    marks = schema["properties"]["marks"]
    assert list(marks["properties"]) == list(IDS)   # verbatim, and in order
    assert marks["required"] == list(IDS)
    assert marks["additionalProperties"] is False
    entry = marks["properties"]["work"]
    assert entry["required"] == ["mark", "quote", "why"]
    assert entry["properties"]["mark"]["enum"] == list(verdict.MARKS)


def test_an_instance_of_the_schema_is_a_reply_the_parser_reads():
    """The schema and `prompt.parse` must describe the same object.

    This is the test that catches the obvious wrong shape, one property per id at
    the top level with no `marks` mapping: `prompt.parse`
    requires `doc["marks"]` to be a mapping, so a `format` written that way would make
    every ollama reply `unreadable` - for every posting, with a green suite.
    """
    request = make_request()
    schema = providers.answer_schema(IDS)
    reply = json.dumps(_instance(schema, request.reference))
    marks = prompt.parse(reply, CRITERIA, request.reference)
    assert set(marks) == set(IDS)
    assert marks["work"]["mark"] in verdict.MARKS


def test_the_schema_is_deterministic():
    assert json.dumps(providers.answer_schema(IDS)) == \
        json.dumps(providers.answer_schema(IDS))


# ---- the module's own guarantees -------------------------------------------------

SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "vedetta", "review", "providers.py")


def test_the_module_writes_nowhere():
    """No logger and no call that writes to the terminal, asserted against the source.

    It is how "no key and no full prompt in logs" is guaranteed by construction
    rather than by care: this module returns, and the caller decides what to store.
    """
    with open(SOURCE, encoding="utf-8") as handle:
        source = handle.read()
    assert "import logging" not in source
    assert not re.search(r"\bprint\s*\(", source)


def test_the_module_does_not_import_the_adapters():
    """The review package stays self-contained: a change to the adapters' client -
    which follows redirects - cannot quietly change where a key may go."""
    with open(SOURCE, encoding="utf-8") as handle:
        source = handle.read()
    assert not re.search(r"^\s*(from|import)\s+\S*adapters", source, re.M)


def test_the_duplicated_defaults_match_the_file_they_were_copied_from():
    """They are duplicated by value on purpose; this is what keeps them in step."""
    assert providers.DEFAULT_MAX_OUTPUT_TOKENS == settings.DEFAULT_MAX_OUTPUT_TOKENS
    assert providers.DEFAULT_TIMEOUT_SECONDS == settings.DEFAULT_TIMEOUT_SECONDS
    assert providers._CHARS_PER_TOKEN == settings._CHARS_PER_TOKEN
    assert providers.DIALECTS == settings._DIALECTS
    assert providers._MARKS == verdict.MARKS


def test_the_defaults_are_used_when_the_keys_are_absent():
    provider = make_provider()
    del provider["max_output_tokens"]
    del provider["timeout_seconds"]
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(provider, make_request(), env={}, transport=transport)
    assert isinstance(result, providers.Answer)
    assert json.loads(seen[0].content)["options"]["num_predict"] == \
        providers.DEFAULT_MAX_OUTPUT_TOKENS


# ---- what the server itself reported: the model, and the token counts ------------

COUNTED = {
    "ollama": {"model": "a-model:3b",
               "message": {"role": "assistant", "content": "the answer"},
               "done": True, "done_reason": "stop",
               "prompt_eval_count": 1234, "eval_count": 56},
    "openai": {"model": "a-model-0", "object": "chat.completion",
               "choices": [{"index": 0, "finish_reason": "stop",
                            "message": {"role": "assistant",
                                        "content": "the answer"}}],
               "usage": {"prompt_tokens": 1234, "completion_tokens": 56,
                         "total_tokens": 1290}},
    "anthropic": {"model": "a-model-1", "type": "message",
                  "content": [{"type": "text", "text": "the answer"}],
                  "stop_reason": "end_turn",
                  "usage": {"input_tokens": 1234, "output_tokens": 56}},
}


def send_reply(reply, dialect="ollama", **over):
    """Send one request against a mock answering `reply`, and return the result."""
    transport, _ = capturing(answering(reply))
    return providers.send(
        make_provider(dialect=dialect, url="https://host.invalid", hosted=True,
                      **over),
        make_request(), env={}, transport=transport)


@pytest.mark.parametrize("dialect", ["ollama", "openai", "anthropic"])
def test_each_dialect_reports_its_model_and_its_token_counts(dialect):
    """`ai_review.model_reported`, `prompt_tokens` and `output_tokens` have no other
    source: each dialect puts them somewhere different, and ollama's counters are at
    the top level rather than under `usage`."""
    result = send_reply(COUNTED[dialect], dialect)
    assert isinstance(result, providers.Answer), f"got {result}"
    assert result.model_reported == COUNTED[dialect]["model"]
    assert (result.prompt_tokens, result.output_tokens) == (1234, 56)


@pytest.mark.parametrize("dialect", ["ollama", "openai", "anthropic"])
def test_counts_that_the_server_did_not_report_are_none(dialect):
    """None, and never a guess: a stored 0 would read as "the server said none"."""
    reply = {key: value for key, value in COUNTED[dialect].items()
             if key not in ("usage", "prompt_eval_count", "eval_count")}
    result = send_reply(reply, dialect)
    assert isinstance(result, providers.Answer), f"got {result}"
    assert result.prompt_tokens is None
    assert result.output_tokens is None
    assert result.model_reported == COUNTED[dialect]["model"]


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": "1234", "completion_tokens": "56"},   # text
    {"prompt_tokens": 12.5, "completion_tokens": 5.5},      # fractional
    {"prompt_tokens": -1, "completion_tokens": -1},         # negative
    {"prompt_tokens": True, "completion_tokens": False},    # YAML's other trap
    "1234 and 56",                                          # not a mapping
])
def test_a_count_that_is_not_a_whole_number_is_none(usage):
    reply = dict(COUNTED["openai"], usage=usage)
    result = send_reply(reply, "openai")
    assert isinstance(result, providers.Answer), f"got {result}"
    assert (result.prompt_tokens, result.output_tokens) == (None, None)


@pytest.mark.parametrize("model", [None, 7, {"name": "a-model"}])
def test_a_model_the_server_did_not_name_is_an_empty_string(model):
    reply = dict(COUNTED["ollama"])
    if model is None:
        del reply["model"]
    else:
        reply["model"] = model
    result = send_reply(reply, "ollama")
    assert isinstance(result, providers.Answer), f"got {result}"
    assert result.model_reported == ""


def test_the_reported_model_is_the_servers_word_and_not_the_configuration():
    """Which is the point of the field: a local tag rebuilt under the same name is
    a known risk that is not detected, and this is what would show it if
    the server renamed it."""
    reply = dict(COUNTED["ollama"], model="something-else:latest")
    result = send_reply(reply, "ollama")
    assert result.model_reported == "something-else:latest"
    assert result.model_reported != make_provider()["model"]


def test_a_capped_reply_reports_no_model_and_no_counts():
    """It was never parsed, so there is nothing to report."""
    transport, _ = capturing(answering(json.dumps(ollama_reply("x" * 40000))))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert result.capped is True
    assert (result.model_reported, result.prompt_tokens, result.output_tokens) == \
        ("", None, None)


# ---- the status and the size of the body are independent axes --------------------

# The outcome expected for each status, and `None` where an `Answer` is expected.
STATUS_MATRIX = {200: None, 201: "misconfigured", 302: "misconfigured",
                 400: "misconfigured", 401: "misconfigured", 429: "busy",
                 500: "refused", 503: "busy"}


@pytest.mark.parametrize("over_the_cap", [False, True], ids=["short", "over-the-cap"])
@pytest.mark.parametrize("status", sorted(STATUS_MATRIX))
def test_the_outcome_does_not_change_with_the_size_of_the_body(status, over_the_cap):
    """The matrix that was missing, and the defect it found.

    While the byte cap was checked **before** the status, every one of these statuses
    came back as `Answer(capped=True, cut_off=True)` as soon as its body ran past
    8 kB - and a WAF or proxy error page over 8 kB is ordinary. The misattribution
    was exactly what this module exists to prevent: a 401 from a wrong key would spend
    all three of the posting's attempts and tell the operator that the model's answer
    had been cut off, and a 503 would never reach the worker's backoff, so it would
    keep calling while the server rate-limited it.

    Both axes are varied together on purpose: every cap test used status 200 and
    every status test used a short body, which is the same two-axis blind spot as the
    worst defect of the parser in `prompt.py`.
    """
    text = "x" * 20000 if over_the_cap else "the answer"
    body = json.dumps(ollama_reply(text))
    assert (len(body) > providers.MAX_REPLY_BYTES) is over_the_cap
    transport, _ = capturing(answering(body, status=status))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)

    expected = STATUS_MATRIX[status]
    if expected is None:
        assert isinstance(result, providers.Answer), f"got {result}"
        assert result.capped is over_the_cap
        assert result.cut_off is over_the_cap
    else:
        assert isinstance(result, providers.Refusal), f"got {result}"
        assert result.outcome == expected
        assert result.status == status


@pytest.mark.parametrize("status", [201, 202, 203, 206])
def test_only_200_is_an_answer(status):
    """A 202 means "queued, this is not it" and a 206 is a fragment. Parsed as a
    whole review, a fragment fails as `unreadable`, which blames the model and spends
    three attempts; refusing it names the status, and the operator can act."""
    result = send_reply(json.dumps(ollama_reply("the answer")), "ollama")
    assert isinstance(result, providers.Answer)  # the same body at 200 is an answer

    transport, _ = capturing(answering(ollama_reply("the answer"), status=status))
    refused = providers.send(make_provider(), make_request(), env={},
                             transport=transport)
    assert isinstance(refused, providers.Refusal), f"got {refused}"
    assert refused.outcome == "misconfigured"
    assert refused.status == status
    assert str(status) in refused.error
    # The sentence a 2xx gets is its own, and is pinned here because the branch that
    # writes it is deletable without changing the outcome: the `status != 200` rule
    # would catch a 201 anyway, and tell the operator to check their key. A mutation
    # proved that, so the wording is part of what is tested.
    assert "not a whole answer" in refused.error
    assert "key named by" not in refused.error


# ---- `provider.extra` may add parameters, not rewrite the request ----------------

@pytest.mark.parametrize("value", ["replaced", None], ids=["a-value", "null"])
@pytest.mark.parametrize("name", list(providers._EXTRA_RESERVED))
def test_extra_may_not_rewrite_the_request_itself(name, value):
    """`messages`, `system`, `model` and `stream` are the request, not parameters of
    it, and G7 must not depend on what the configuration says.

    `extra: {messages: ...}` would replace the brief, the criteria and the advert;
    `system` the same for anthropic; `model` would send one model while the stored row
    and the request hash named another; and `stream: null` would remove our
    `"stream": false`, and Ollama streams by default, so the reply would become NDJSON
    - which the shape message would then blame on the dialect, in a sentence that
    would be a lie. There are three previews of a request, all built from
    `prompt.build`, which knows nothing about `extra`.
    """
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(extra={name: value}), make_request(),
                            env={}, transport=transport)
    assert seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert name in result.error
    assert "preview" in result.error


def test_everything_else_in_extra_is_still_free_form():
    """`options` and `format` included: those are parameters, and a server that needs
    a different one must be reachable without a code change."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(
        make_provider(extra={"format": "json", "keep_alive": "5m",
                             "options": {"top_k": 10}}),
        make_request(), ids=IDS, env={}, transport=transport)
    assert isinstance(result, providers.Answer), f"got {result}"
    body = json.loads(seen[0].content)
    assert body["format"] == "json"
    assert body["keep_alive"] == "5m"
    assert body["options"] == {"top_k": 10, "num_ctx": 8192}
    # And the four that are refused are exactly the ones the request is made of.
    assert providers._EXTRA_RESERVED == ("messages", "system", "model", "stream")


# ---- holes a first version left open, each closed and pinned here ----------------

class CountingServer(RawServer):
    """A loopback server that records how many requests it was given.

    Needed because the leak that mattered most happens only with a **real**
    transport: `MockTransport` never lets h11 validate a header, so a key with a
    newline in it is refused by nothing and the whole file sees nothing wrong.
    """

    def __init__(self, script=None):
        self.seen = []

        def record(connection):
            self.seen.append(read_request(connection))
            payload = json.dumps(ollama_reply("the answer")).encode("utf-8")
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                               b"Content-Length: " + str(len(payload)).encode() +
                               b"\r\n\r\n" + payload)

        super().__init__(script or record)


SHARP_S_HOST = "api.aßistant.example"   # German sharp s
FOLDED_HOST = "api.assistant.example"        # what casefold() turns it into


def test_the_pin_compares_the_host_httpx_will_connect_to():
    """The IDNA bypass, measured: `casefold()` maps the sharp s to `ss`, while httpx
    encodes the host with IDNA 2008, which keeps it - so a pin set to
    `api.assistant.example` matched a URL set to `api.aßistant.example` and the key
    went to `api.xn--aistant-0va.example`, a different registrable domain whose owner
    can hold a valid certificate for it. Editing the URL in a browser with no login
    must not be able to move the key; that is the only thing the pin is for."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(
        make_provider(url=f"https://{SHARP_S_HOST}", hosted=True), make_request(),
        env={"VEDETTA_AI_API_KEY": FAKE_KEY, "VEDETTA_AI_API_HOST": FOLDED_HOST},
        transport=transport)
    assert seen == [], "the key was sent to a host the pin does not name"
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert FAKE_KEY not in result.error
    # And the message names the host it would really have connected to.
    assert "xn--" in result.error


def test_the_pin_matches_the_same_name_written_either_way():
    """Both sides go through the same encoding, so an operator who writes the
    non-ASCII form is compared like for like rather than refused."""
    for pinned in (SHARP_S_HOST, "api.xn--aistant-0va.example"):
        transport, seen = capturing(answering(ollama_reply("the answer")))
        result = providers.send(
            make_provider(url=f"https://{SHARP_S_HOST}", hosted=True), make_request(),
            env={"VEDETTA_AI_API_KEY": FAKE_KEY, "VEDETTA_AI_API_HOST": pinned},
            transport=transport)
        assert isinstance(result, providers.Answer), f"{pinned}: got {result}"
        assert seen[0].headers.get("authorization") == f"Bearer {FAKE_KEY}"


@pytest.mark.parametrize("key,label", [
    ("sk-line-one\nsk-line-two", "a newline"),
    ("sk-with-a-nul\x00end", "a NUL"),
    ("sk-tèst-key", "a non-ASCII character"),
    ("sk-part-one sk-part-two", "a space"),
    ("sk-tab\tkey", "a tab"),
])
def test_a_key_that_cannot_be_a_header_value_is_refused_before_sending(key, label):
    """Two silent failures, closed by one check.

    A key with a newline reached h11, which refused it with `LocalProtocolError:
    Illegal header value b'Bearer sk-line-one\\nsk-line-two'` - a **bytes repr**, so
    the newline is in the message as backslash-n and the exact substring the redactor
    replaces is not there. The whole key was stored in `Refusal.error` and shown on a
    page with no login, labelled `unreachable`. And a non-ASCII key raised
    `UnicodeEncodeError` straight out of `send`, which in the worker is an unhandled
    exception in a daemon thread.
    """
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(), make_request(),
                            env={"VEDETTA_AI_API_KEY": key,
                                 "VEDETTA_AI_API_HOST": "127.0.0.1"},
                            transport=transport)
    assert seen == [], label
    assert isinstance(result, providers.Refusal), label
    assert result.outcome == "misconfigured"
    assert "VEDETTA_AI_API_KEY" in result.error
    # No fragment of the key, and no hint of which character was wrong: all of that
    # is the key in instalments.
    for part in key.replace("\n", " ").replace("\t", " ").split():
        if len(part) >= 4:
            assert part not in result.error, label
    assert repr(key)[1:-1] not in result.error


@pytest.mark.loopback
def test_a_two_line_key_file_leaks_nothing_through_a_real_socket():
    """The leak needed a real transport to exist, so the fix is proved against one."""
    import tempfile
    server = CountingServer()
    handle = tempfile.NamedTemporaryFile("w", suffix=".key", delete=False,
                                         encoding="utf-8")
    try:
        handle.write("sk-line-one\nsk-line-two\n")
        handle.close()
        result = providers.send(
            make_provider(url=server.url, timeout_seconds=5), make_request(),
            env={"VEDETTA_AI_API_KEY_FILE": handle.name,
                 "VEDETTA_AI_API_HOST": "127.0.0.1"})
    finally:
        server.close()
        os.unlink(handle.name)
    assert server.seen == []
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    for fragment in ("sk-line-one", "sk-line-two", "sk-line"):
        assert fragment not in repr(result)


def test_a_key_file_of_only_whitespace_is_misconfigured(tmp_path):
    """Someone who set the variable meant a key; sending without one silently is the
    kind of silence this project refuses."""
    path = tmp_path / "blank.key"
    path.write_text("   \n\n", encoding="utf-8")
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(make_provider(), make_request(),
                            env={"VEDETTA_AI_API_KEY_FILE": str(path)},
                            transport=transport)
    assert seen == []
    assert result.outcome == "misconfigured"
    assert "VEDETTA_AI_API_KEY_FILE" in result.error


@pytest.mark.loopback
def test_the_header_phase_is_bounded_by_the_watchdog():
    """`client.stream()` does not return until the headers are complete, so no check
    of ours can run during the header phase - and httpx's read timeout bounds the
    pause between two bytes, not the total. Measured: one header line every 0.3 s ran
    for 6.03 s against a budget of 1 s, and with more lines it is unbounded."""
    def header_drip(connection):
        read_request(connection)
        connection.sendall(b"HTTP/1.1 200 OK\r\n")
        for index in range(40):
            time.sleep(0.2)
            connection.sendall(b"X-Padding-%d: still going\r\n" % index)
        connection.sendall(b"Content-Length: 2\r\n\r\n{}")

    server = RawServer(header_drip)
    try:
        started = time.monotonic()
        result = providers.send(make_provider(url=server.url, timeout_seconds=0.8),
                                make_request(), env={})
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert isinstance(result, providers.Refusal), f"got {result}"
    assert result.outcome == "timeout"
    assert elapsed < 3.0, elapsed          # the drip alone would run for 8 s
    assert result.status is None           # the headers never finished


@pytest.mark.loopback
def test_a_normal_call_is_untouched_by_the_watchdog():
    """The timer is cancelled in a `finally`, so it cannot fire after a return.

    Asserted on the timer itself and not only on the answer, because a leaked timer
    is almost invisible: it would close a client that is already closed, which breaks
    nothing, while leaving one live thread per call for as long as the budget - at the
    default of 600 s, one thread per review for ten minutes. `Timer.cancel()` sets
    `finished`, so a cancelled timer is distinguishable from a waiting one with no
    sleeping and no race.
    """
    before = set(threading.enumerate())
    server = CountingServer()
    try:
        result = providers.send(make_provider(url=server.url, timeout_seconds=600),
                                make_request(), env={})
        waiting = [thread for thread in threading.enumerate()
                   if thread not in before and isinstance(thread, threading.Timer)
                   and not thread.finished.is_set()]
        time.sleep(1.2)   # past when a 0.8 s timer would have fired
        again = providers.send(make_provider(url=server.url, timeout_seconds=0.8),
                               make_request(), env={})
    finally:
        server.close()
    assert isinstance(result, providers.Answer), f"got {result}"
    assert isinstance(again, providers.Answer), f"got {again}"
    assert len(server.seen) == 2
    assert waiting == [], "a watchdog timer was left waiting after the call returned"


@pytest.mark.loopback
def test_a_dripping_body_after_a_503_is_busy_and_keeps_its_retry_after():
    """Measured: a 503 carrying `Retry-After: 30` whose twelve-byte body arrived one
    byte at a time was reported as `timeout`, which spends one of the posting's three
    attempts and throws the Retry-After away. Once the status is known, the status
    decides, whatever goes wrong afterwards."""
    def slow_503(connection):
        read_request(connection)
        connection.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 30\r\n"
                           b"Content-Type: application/json\r\n"
                           b"Content-Length: 12\r\n\r\n")
        for byte in b'{"busy":1}  ':
            time.sleep(0.25)
            connection.sendall(bytes([byte]))

    server = RawServer(slow_503)
    try:
        result = providers.send(make_provider(url=server.url, timeout_seconds=0.8),
                                make_request(), env={})
    finally:
        server.close()
    assert isinstance(result, providers.Refusal), f"got {result}"
    assert result.outcome == "busy"          # not `timeout`: it consumes no attempt
    assert result.status == 503
    assert result.retry_after == 30.0


@pytest.mark.loopback
def test_a_503_whose_connection_dies_mid_body_is_still_busy():
    """The same rule as the dripping 503, on the path that fails rather than overruns.

    A server that promises a hundred bytes and then goes away mid-reply makes httpx
    raise, and the status is already known by then: calling that `unreachable` would
    be defensible, but calling it anything other than `busy` throws away the
    `Retry-After` the server did manage to send, which is the one thing it asked for.
    """
    def dies_mid_body(connection):
        read_request(connection)
        head = ("HTTP/1.1 503 Service Unavailable\r\n"
                "Retry-After: 7\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: 100\r\n\r\n")
        # A hundred promised, fourteen sent, then the connection is **reset**. A
        # plain close is not enough to measure anything: httpx ends the stream at the
        # short body without raising, so the ordinary path classifies it and the test
        # cannot tell the handler from it. SO_LINGER with a zero timeout sends RST,
        # which is what a server being killed looks like, and that does raise.
        connection.sendall(head.encode("ascii") + b'{"busy": true}')
        time.sleep(0.3)   # long enough that the client has the headers
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                              struct.pack("ii", 1, 0))
        connection.close()

    server = RawServer(dies_mid_body)
    try:
        result = providers.send(make_provider(url=server.url, timeout_seconds=5),
                                make_request(), env={})
    finally:
        server.close()
    assert isinstance(result, providers.Refusal), f"got {result}"
    assert result.outcome == "busy", result.error
    assert result.status == 503
    assert result.retry_after == 7.0


def test_no_compression_is_asked_for():
    transport, seen = capturing(answering(ollama_reply()))
    providers.send(make_provider(), make_request(), env={}, transport=transport)
    assert seen[0].headers.get("accept-encoding") == "identity"


@pytest.mark.parametrize("encoding,refused", [
    ("gzip", True), ("deflate", True), ("br", True), ("GZIP", True),
    ("identity", False), ("", False),
])
def test_a_compressed_reply_is_refused_and_not_read(encoding, refused):
    """`iter_bytes()` yields only decoded output, so a raw chunk that decodes to
    nothing never reaches the deadline check: measured at 6.23 s against a budget of
    1 s through deflate. A compressed reply cannot be measured against the time and
    size limits before it is decompressed, so it is not read at all."""
    transport, _ = capturing(answering(ollama_reply("the answer"), status=200,
                                       headers={"Content-Encoding": encoding}))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    if refused:
        assert isinstance(result, providers.Refusal), f"got {result}"
        assert result.outcome == "misconfigured"
        assert result.status == 200
        assert "compress" in result.error
    else:
        assert isinstance(result, providers.Answer), f"got {result}"
        assert result.text == "the answer"


@pytest.mark.parametrize("dialect,extra", [
    ("openai", {"max_tokens": 4000}),
    ("openai", {"max_completion_tokens": 4000}),
    ("anthropic", {"max_tokens": 4000}),
    ("ollama", {"options": {"num_ctx": 8192, "num_predict": 4000}}),
])
def test_extra_cannot_slip_past_the_reply_cap_pre_check(dialect, extra):
    """Measured: `extra: {max_tokens: 4000}` and `extra: {options: {num_predict:
    4000}}` were both sent while the same number in `provider.max_output_tokens` was
    refused - so the prevention layer was bypassable from the file it protects. The
    check reads the limit off the body after the merge."""
    transport, seen = capturing(answering(ollama_reply()))
    result = providers.send(
        make_provider(dialect=dialect, url="https://host.invalid", hosted=True,
                      extra=extra),
        make_request(), env={}, transport=transport)
    assert seen == []
    assert isinstance(result, providers.Refusal), f"got {result}"
    assert result.outcome == "misconfigured"
    assert "4000" in result.error
    assert "2560" in result.error


def test_a_higher_limit_written_in_extra_is_the_one_that_is_checked():
    """And a lower one is accepted, so the check reads the body and not the file."""
    transport, seen = capturing(answering(openai_reply("the answer")))
    result = providers.send(
        make_provider(dialect="openai", max_output_tokens=4000,
                      extra={"max_tokens": 500}),
        make_request(), env={}, transport=transport)
    assert isinstance(result, providers.Answer), f"got {result}"
    assert json.loads(seen[0].content)["max_tokens"] == 500


def test_a_key_cut_in_half_by_the_cap_does_not_reach_the_error():
    """Measured before it was fixed: 15 characters of the key reached `error` from a 401
    whose body is 8,170 spaces followed by the echoed header. The cap cuts the key in
    half, exact-substring redaction cannot see half a key, and `_one_line` then
    collapses the spaces, which pulls the cut end into the window."""
    def echo(request):
        padding = " " * (providers.MAX_REPLY_BYTES - 22)
        return streamed(401, padding + request.headers.get("authorization", ""))

    transport, _ = capturing(echo)
    result = providers.send(
        make_provider(), make_request(),
        env={"VEDETTA_AI_API_KEY": FAKE_KEY, "VEDETTA_AI_API_HOST": "127.0.0.1"},
        transport=transport)
    assert isinstance(result, providers.Refusal)
    assert result.outcome == "misconfigured"
    assert not any(FAKE_KEY[:length] in result.error
                   for length in range(4, len(FAKE_KEY) + 1)), result.error


@pytest.mark.parametrize("padding", list(range(170, 200)))
def test_a_key_straddling_the_shortening_boundary_does_not_reach_the_error(padding):
    """Redaction happens BEFORE shortening, and this is what holds that order: cutting
    at 200 characters first would leave the first half of the key in the message,
    where exact-substring redaction can no longer find it.

    Swept across thirty paddings rather than guessed at. A single one does not do it:
    the first version of this test used 190 characters, which - with the seven of
    "Bearer " - put the cut exactly at the first character of the key, so the mutation
    "shorten first, redact afterwards" left nothing of it behind and survived.
    """
    transport, _ = capturing(lambda request: streamed(
        400, "x" * padding + request.headers.get("authorization", "") + " and more"))
    result = providers.send(
        make_provider(), make_request(),
        env={"VEDETTA_AI_API_KEY": FAKE_KEY, "VEDETTA_AI_API_HOST": "127.0.0.1"},
        transport=transport)
    assert not any(FAKE_KEY[:length] in result.error
                   for length in range(4, len(FAKE_KEY) + 1)), result.error


def test_a_body_of_exactly_the_cap_is_read_whole_and_not_capped():
    """The boundary itself, so that `>` written as `>=` cannot survive."""
    filler = "x" * 100
    body = json.dumps(ollama_reply(filler))
    filler = "x" * (100 + providers.MAX_REPLY_BYTES - len(body))
    body = json.dumps(ollama_reply(filler))
    assert len(body) == providers.MAX_REPLY_BYTES
    transport, _ = capturing(answering(body))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert isinstance(result, providers.Answer), f"got {result}"
    assert result.capped is False
    assert result.cut_off is False
    assert result.text == filler


@pytest.mark.parametrize("nasty", [
    "‮",      # right-to-left override
    "​",      # zero-width space
    "⁦",      # left-to-right isolate
    "\x00",        # NUL
    "\x1b",        # ESC, the start of a terminal sequence
    "\x07",        # BEL
    "﻿",      # byte-order mark
    "\x9b",        # C1 control, a CSI in some terminals
])
def test_a_server_cannot_put_control_or_bidi_characters_in_a_stored_error(nasty):
    """A right-to-left override can make a stored error read as a different sentence
    than the one it is, and the page that shows it has no login in front of it."""
    transport, _ = capturing(lambda request: streamed(
        400, f"rejected{nasty}because{nasty}of{nasty}reasons"))
    result = providers.send(make_provider(), make_request(), env={},
                            transport=transport)
    assert isinstance(result, providers.Refusal)
    assert nasty not in result.error
    assert "rejected" in result.error


@pytest.mark.parametrize("address,sent", [
    ("2002:808:808::1", False),         # 6to4 carrying 8.8.8.8
    ("2001:0:808:808::1", False),       # Teredo carrying 8.8.8.8
    ("2002:a00:1::1", True),         # 6to4 carrying 10.0.0.1
    ("2001:0:a00:1::1", True),       # Teredo carrying 10.0.0.1
])
def test_an_ipv6_address_carrying_a_public_ipv4_one_is_refused(address, sent):
    """`::ffff:8.8.8.8` is already refused because it is `is_global`; 6to4 and Teredo
    are not, so the check cleared them while a packet to one leaves the network."""
    transport, seen = capturing(answering(ollama_reply("the answer")))
    result = providers.send(make_provider(url="http://model.invalid"), make_request(),
                            env={}, transport=transport, resolve=resolver(address))
    assert bool(seen) is sent, f"{address}: {result}"
    if not sent:
        assert result.outcome == "misconfigured"
        assert providers.LOCAL_ONLY_LIMIT in result.error
