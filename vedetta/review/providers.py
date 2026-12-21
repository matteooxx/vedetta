"""The only code in this program that sends text to a model.

Three request dialects, one deliberately hardened client, and a result the worker can
store without knowing anything about HTTP: `Answer` when the server answered with an
answer, `Refusal` for everything a server or a network can do to us.
`send` never raises for either of those. It raises only for a programming error on
this side of the call - a `request` that is not the `prompt.Request` it must be.

**Why this module is written defensively rather than briefly.** Every other part of
the review fails loudly. Three of the failures available here have no symptom at all:
a followed redirect hands the key to whatever host the redirect names and the request
still succeeds; a server that echoes the request body in its 400 puts the key on a
page that has no login in front of it and nothing goes red; and a proxy variable
honoured sends every request, key included, through a third party whose reply still
parses. So `follow_redirects=False`, `trust_env=False`, and every string that can
reach `Refusal.error` goes through one redactor on its way out.

The client here differs from `vedetta/adapters/base.py`'s on purpose - that one
follows redirects, which is right for reading a public job board and wrong for
carrying a credential. Nothing in this package imports that module, not even its
`USER_AGENT`: the review package stays self-contained, so that a change to the
adapters' client cannot quietly change where a key may go.

**Nothing here writes anywhere.** No logger, no standard-output call, no file. This
module returns, and the caller decides what to store; that is how "no key and no full
prompt in logs" is guaranteed by construction rather than by care. A test asserts it
against this file's own source text.

The reply's own `model` and its token counts are carried back on `Answer`, because
`ai_review.model_reported`, `prompt_tokens` and `output_tokens` have no other source,
and the first of them is the only record of which model actually answered. Each is read
where its dialect puts it, and anything absent or not a whole number is `None` - never
a guess, and never a crash. A reply cut by the byte cap was never parsed, so all three
are empty there.

What is not redacted, also stated: `Answer.text` is the model's reply exactly as the
dialect carried it, because it is evidence and it is stored as evidence. A server that
echoed the key in a successful reply's text would put it in `ai_review.reply`. The
contract of the redactor is `Refusal.error`, which is where a server's own words
otherwise end up.
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

# The cap on a reply, in bytes, and it is not arbitrary. The parser's `prompt._objects`
# is quadratic in the number of `{` in the reply, and it runs in the interface's own
# process.
#
# **The cost is a range, not a number, and an earlier version of this comment gave one
# number as if it were the whole truth.** Three sets of figures, all over a body of
# nothing but `{`, consuming the generator:
#
#   first, one shot:        2,000 -> 0.155 s  8,000 -> 2.46 s   32,000 -> 65.7 s
#   second, fresh process:  2,000 -> 0.078 s  8,192 -> 1.32 s   32,000 -> 132 s
#                           (taken again, independently: 2,000 -> 0.082 s,
#                            8,192 -> 1.304 s, 16,000 -> 16.5 s)
#   second, five replies    8,192 braces five times in a row ->
#   in ONE long-lived       1.311, 1.276, 6.486, 8.449, 8.285 s
#   process:
#
# So one reply at the cap costs about **1.3 s in a fresh process and about 8.3 s from
# the third such reply onwards in a long-lived one** - a 6.4x degradation that settles
# at the high figure rather than drifting on, most likely garbage collection or heap
# fragmentation from the transient objects, reported as a measurement and deliberately
# not modelled. Two careful measurements of this pure function disagreed by six times,
# and **the disagreement was the result that mattered**: the figure anybody takes
# casually is the LOW end, and the interface is a process that lives for days, so the
# figure a reader actually suffers is the high one.
#
# Two consequences, and the second is why this is a note rather than a number. (1) The
# cap is what keeps a broken or hostile server from stalling the interface, so it
# belongs here, before the bytes ever reach the parser: 32 kB of braces is minutes of
# that thread at either end of the range, and the megabyte first proposed for it
# would allow that many times over. (2) **The cap alone does not bound the cost**,
# because 8 kB of braces is still seconds of it - which is why `review/worker.py`
# counts the braces and records a reply with more than `MAX_BRACES` of them as
# unreadable without parsing it. A guard sized from the low end alone would have been
# sized wrong.
#
# (The bound first proposed was 1 MB; the measurements above are why it is 8,192 bytes
# instead, and ADR-0018 A4 records the second set of figures and the same characterisation.)
MAX_REPLY_BYTES: int = 8192

DIALECTS: tuple[str, ...] = ("ollama", "openai", "anthropic")

ANTHROPIC_VERSION: str = "2023-06-01"

# Generic on purpose: no host name, no personal detail, and what it claims is true -
# one request per `send`, no session kept, and no concurrency in this module.
USER_AGENT: str = (
    "vedetta/0.1 (self-hosted job-posting monitor; AI review; one request at a time)"
)

LOCAL_ONLY_LIMIT: str = (
    "With 'provider.hosted: false' the address is checked before anything is sent and "
    "a public one is refused, but httpx resolves the name again when it connects, so a "
    "name that answers with a private address at the check and a public one a moment "
    "later is not caught."
)
"""The one limit of the local-only check, in one sentence.

It is a limit of the mechanism and not a bug to be fixed here - ADR-0018 A5 states
and accepts it - so it must reach a user-facing text rather than live in a comment:
the review page and the documentation must display this string, and the
`misconfigured` message for a public address carries it.
"""

REDACTED: str = "[key redacted]"

# Duplicated BY VALUE from `vedetta/review/settings.py`, deliberately and not
# imported: `vedetta/review/__init__.py` imports nothing, and this module must not be
# the reason a caller of `settings` drags in `httpx`, or the reverse. Keep these in
# step with that file - it is the one that validates what the operator wrote - and a
# test in tests/test_review_providers.py compares them to it so a drift goes red.
DEFAULT_MAX_OUTPUT_TOKENS: int = 900
DEFAULT_TIMEOUT_SECONDS: int = 600

# Also duplicated by value: `settings._CHARS_PER_TOKEN`, which is a private name.
# Three characters a token is pessimistic on purpose, and the same number must be
# used here or the two checks would disagree about which configuration fits.
_CHARS_PER_TOKEN = 3.0

# What a reply costs beyond the answer itself: the JSON envelope the dialect wraps it
# in, the echoed model name, the counters. Allowed for in the pre-check below, so
# that a configuration whose answer could not fit under the cap is prevented rather
# than detected.
_ENVELOPE_BYTES = 512

# A connect that takes longer than this is not coming, whatever the total budget is.
#
# **What bounds the total, stated correctly after two wrong versions.** httpx's read
# timeout bounds the pause between two bytes, not the elapsed time: measured, 6.23 s
# of a dripping body against a 2.0 s read timeout with nothing raised, and 6.03 s of
# a dripping *header* against a 1 s budget. The per-chunk check below cannot see the
# header phase at all, because `client.stream()` does not return until the headers
# are complete. So the bound is the watchdog in `send`, which closes the client at
# the budget and therefore covers connect, headers and body together: the request
# phase is at most the budget plus the overhead of noticing.
#
# What the watchdog does NOT cover, because it is armed after it: the name lookup for
# `hosted: false`, which uses the resolver's own timeout. The earlier claim of "about
# 2 x timeout + 10 s" was false in both directions - too loose for the request and
# silent about the lookup. At the default budget of 600 s the request phase stays
# well inside the lease the worker holds on a running review, 2 x timeout + 60 s.
_CONNECT_CEILING = 10.0

# The four marks, written out rather than imported from `review.verdict` for the same
# reason as the defaults above. `answer_schema` is the only user.
_MARKS = ("met", "partly", "not_met", "unstated")

# The path each dialect posts to, appended to `url.rstrip("/")`. So a `url` of
# `http://h/v1` with the openai dialect gives `http://h/v1/chat/completions`, which
# is what a reader who wrote the `/v1` expects, and `http://h` gives
# `http://h/chat/completions`.
_PATHS = {
    "ollama": "/api/chat",
    "openai": "/chat/completions",
    "anthropic": "/v1/messages",
}

# The word each dialect uses for "I stopped because the answer got too long".
_LENGTH_REASON = {"ollama": "length", "openai": "length", "anthropic": "max_tokens"}

# The four keys `provider.extra` may not touch, whether set to a value or to null.
# They are not parameters of the request, they ARE the request: `messages` and
# `system` carry the brief, the criteria and the advert, `model` is what the stored
# row and the request hash name, and `stream` decides whether the reply is one JSON
# object or a stream of them (Ollama streams by default, so removing our `false`
# would turn every reply into NDJSON - which the shape message would then blame on
# the dialect, in a sentence that would be a lie). There are three previews
# of what is sent - Check, /ai-review/<id>/request.txt, and `--show` - and all three
# are built from `prompt.build`, which knows nothing about `extra`: if these four
# were replaceable, no preview would be what leaves the machine. Guarantee G7 must
# not depend on what the configuration says. Everything else stays free-form.
_EXTRA_RESERVED = ("messages", "system", "model", "stream")

_KEY_VAR = "VEDETTA_AI_API_KEY"
_KEY_FILE_VAR = "VEDETTA_AI_API_KEY_FILE"
_KEY_HOST_VAR = "VEDETTA_AI_API_HOST"

# Shown in a `misconfigured` message, and the reason the pin exists at all.
_PIN_RULE = (
    f"The key is sent only when {_KEY_HOST_VAR} is the host in 'provider.url': the "
    f"configuration is edited in a browser with no login in front of it, so editing "
    f"the address there must not be able to move the key to another host. A request "
    f"without the key would be refused by the endpoint anyway, so nothing is sent."
)


@dataclass(frozen=True)
class Answer:
    """A server that answered. Whether the answer is a review is the worker's question.

    The last three fields were added after the first six, and they are what
    `ai_review.model_reported`, `prompt_tokens` and `output_tokens` are written from.
    They are what the **server** said, not what was configured: a local tag silently
    rebuilt under the same name is not detected by them (a known risk), and that is
    the whole reason the reply's own answer is recorded instead of the configuration's.
    """
    text: str        # the model's reply text, exactly as the dialect carried it
    stopped: str     # the server's own finish/done reason, verbatim, or "" if absent
    cut_off: bool    # the server said the answer was stopped by length
    capped: bool     # OUR byte cap cut the body before anything was parsed
    status: int
    seconds: float
    model_reported: str = ""              # the model the server named, "" if absent
    prompt_tokens: int | None = None      # None, never a guess
    output_tokens: int | None = None


@dataclass(frozen=True)
class Refusal:
    """Why nothing was reviewed, in one line fit for a page with no login.

    `outcome` is one of `timeout`, `unreachable`, `refused`, `busy`, `misconfigured`.
    The first is a failure of this posting and consumes an attempt; the other four are
    failures of the endpoint and consume none (ADR-0018 A2). `unreadable`,
    `cut_off`, `input_cut` and `interrupted` are the worker's, decided from an `Answer`,
    and are never returned here.

    `error` is one line, written for the operator, naming what to change. It never
    carries the key, the prompt, the advert, or anything from `profile.yaml`.
    """
    outcome: str
    error: str
    status: int | None
    retry_after: float | None
    seconds: float


# ---- the schema ------------------------------------------------------------------

def _mark_schema() -> dict:
    """One criterion's answer. A fresh dict each time: these go into a sent body."""
    return {
        "type": "object",
        "properties": {
            "mark": {"type": "string", "enum": list(_MARKS)},
            "quote": {"type": "string"},
            "why": {"type": "string"},
        },
        "required": ["mark", "quote", "why"],
        "additionalProperties": False,
    }


def answer_schema(ids) -> dict:
    """The schema the ollama dialect sends as `format`, for the ids being asked.

    The shape is the one `prompt.INSTRUCTIONS` asks for in words: a `reference`, and a
    `marks` object with one entry per id, each with a mark, a quote and a why.

    **The ids are not properties at the TOP level, although that is the obvious
    shape.** That shape is not the one `prompt.parse` reads - it requires
    `doc["marks"]` to be a mapping - so sending it as `format` would force every
    ollama reply into the one shape the parser calls `unreadable`, for every posting,
    with a green suite. The test "an instance of this schema parses" is what keeps
    this function and `prompt.py` from drifting apart.

    Ids are used verbatim as property names, in the order given, so the body is
    deterministic.
    """
    names = [name for name in ids]
    return {
        "type": "object",
        "properties": {
            "reference": {"type": "string"},
            "marks": {
                "type": "object",
                "properties": {name: _mark_schema() for name in names},
                "required": list(names),
                "additionalProperties": False,
            },
        },
        "required": ["reference", "marks"],
        "additionalProperties": False,
    }


# ---- redaction -------------------------------------------------------------------

def _redactor(secrets):
    """Replace each secret's exact text with `REDACTED`, longest first.

    Exact substring replacement is the whole contract: no partial matching, no
    cleverness about it. Longest first, so that a secret which contains another as a
    prefix cannot leave a fragment behind. A key shorter than eight characters is
    redacted like any other - a short key is still a key.
    """
    cleaned = sorted(
        {text for text in secrets if isinstance(text, str) and text.strip()},
        key=len, reverse=True)

    def redact(value) -> str:
        out = str(value)
        for secret in cleaned:
            out = out.replace(secret, REDACTED)
        return out

    return redact


# Characters a server may not put in a stored message, whatever it sends: the C0
# controls and DEL, the C1 block, the zero-width and bidirectional overrides, and the
# byte-order mark. A right-to-left override can make a stored error read as a
# different sentence than the one it is, and a NUL or an ESC can end a line early or
# start a terminal sequence in whatever reads the database. The whitespace among the
# C0 characters never reaches here - `_one_line` splits on it first - so removing
# rather than replacing loses nothing. HTML escaping is the template's job, not this
# one's, and the review page's template owes it.
_UNSAFE = {code: None for code in
           list(range(0x00, 0x20)) + [0x7f] + list(range(0x80, 0xa0))
           + list(range(0x200b, 0x2010))    # zero-width space .. RLM
           + list(range(0x202a, 0x202f))    # LRE .. PDF, the bidi overrides
           + list(range(0x2066, 0x206a))    # LRI .. PDI
           + [0xfeff]}


def _one_line(text) -> str:
    """One line fit to store, whatever a server sent.

    Every run of whitespace becomes a single space, and then every control,
    zero-width and bidirectional character is removed. Every `Refusal.error` passes
    through here, which is what makes that a property of the type rather than a habit
    of each message.
    """
    return " ".join(str(text).split()).translate(_UNSAFE)


def _drop_truncated_secret(text: str, secrets) -> str:
    """Drop a trailing fragment of a secret from text the byte cap cut in half.

    Exact-substring redaction cannot see half a key, so the half has to go. Only a
    **trailing** fragment can exist: the cut is at the end of what was read, and
    anything before it is whole and is redacted normally. The longest matching
    fragment wins, so a secret that is a prefix of another cannot leave a tail.
    """
    cut = 0
    for secret in secrets:
        if not isinstance(secret, str):
            continue
        for length in range(len(secret) - 1, 0, -1):
            if length > cut and text.endswith(secret[:length]):
                cut = length
                break
    return text[:-cut] if cut else text


def _detail(redact, text, limit: int = 200) -> str:
    """A server's own words, fit to be stored: REDACTED FIRST, then shortened.

    The order is load-bearing. Shortening first can cut a key in half, and half a key
    is no longer the exact substring the redactor replaces, so the fragment would
    reach the page.

    This limit does **not** keep the byte cap's cut out of the window, and an earlier
    version of this docstring claimed it did. It is false: a body of 8,170 spaces
    followed by the echoed key is cut mid-key at `MAX_REPLY_BYTES`, and `_one_line`
    then collapses the spaces to one, which pulls the cut end to the front of the
    window. `_body_detail` is what handles that, by dropping the fragment.
    """
    out = _one_line(redact(text))
    return out if len(out) <= limit else out[:limit - 3] + "..."


def _body_detail(redact, buffer, capped: bool, secrets, limit: int = 200) -> str:
    """What a server said, from the bytes that were read. The only reader of a body."""
    text = _text(buffer)
    if capped:
        text = _drop_truncated_secret(text, secrets)
    return _detail(redact, text, limit)


# ---- small readers of the configuration ------------------------------------------

def _whole_or(value, default):
    """A positive whole number, or `default`. Never a bool: YAML reads `yes` as one.

    `settings.problems` already refuses a `provider` number that is not a positive
    whole one, so this is the fallback for a document that was never validated, not a
    second opinion on it.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return default
    return value


def _number_or(value, default) -> float:
    """A positive finite number, or `default`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(default)
    if value != value or value in (float("inf"), float("-inf")) or value <= 0:
        return float(default)
    return float(value)


# ASCII upper to ASCII lower, and nothing else. **Not `casefold`, and this is the
# whole point:** `"api.aßistant.example".casefold()` is `"api.assistant.example"`, so
# a pin set to the second matched a URL set to the first - while httpx encodes that
# host with IDNA 2008, which keeps the sharp s, and connected to
# `api.xn--aistant-0va.example`. Measured: the pin matched and `Bearer <key>` went to
# a different registrable domain, whose owner can hold a valid certificate for it. So
# editing the URL in a browser with no login could redirect the key, which is the one
# thing the pin exists to prevent. Nothing here may fold two distinct hosts together.
_ASCII_LOWER = {code: code + 32 for code in range(ord("A"), ord("Z") + 1)}


def _ascii_lower(text) -> str:
    """ASCII upper to ASCII lower, and nothing else.

    **Unobservable today, and here is why rather than a sample of it.** Both sides of
    the pin go through `httpx.URL`, which IDNA-encodes a host before this is applied,
    so what arrives here is always ASCII punycode - on which `casefold()` and this
    agree, character for character. The mutation to `casefold()` therefore survives,
    and a green suite is not evidence that this function is doing work: what defeats
    the sharp-s bypass is comparing `httpx.URL(...).host` on both sides, not the
    lower-casing. It is kept, and kept separate, because the day someone compares a
    host that has NOT been through IDNA, `casefold()` is what folds two different
    registrable domains into one - and that was a real, measured hole here.
    """
    return str(text).translate(_ASCII_LOWER)


def _strip_port(value) -> str:
    """A host with any port and any IPv6 brackets removed, and nothing else changed.

    A port is not a trust boundary and a host is, so the pin compares hosts only.
    `[::1]:11434`, `127.0.0.1:11434` and `Host.Example` all reduce to the host.
    """
    text = str(value).strip()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end != -1:
            return text[1:end]
    if text.count(":") == 1:
        head, _, tail = text.partition(":")
        if tail.isdigit():
            return head
    return text


def _wire_host(value) -> str:
    """The host as httpx will put it on the wire: IDNA-encoded, ASCII lower-cased.

    Both sides of the pin go through this, so they are compared like for like: an
    operator who writes the non-ASCII form of a name is matched against the same
    encoding of it, and two names that merely fold together are not matched at all.
    A value that cannot be read as a host returns "", which never matches.
    """
    bare = _strip_port(value)
    if not bare:
        return ""
    bracketed = f"[{bare}]" if ":" in bare else bare
    try:
        host = httpx.URL(f"http://{bracketed}").host
    except (httpx.InvalidURL, ValueError, UnicodeError):
        return ""
    return _ascii_lower(host)


def _addresses(host: str, port: int, resolve):
    """Every address `host` stands for, and whether it resolved at all.

    Returns `(addresses, problem)`: `problem` is a sentence when the name does not
    resolve, in which case `addresses` is empty. A literal address in the URL needs
    no resolution and is returned as itself.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return [host], None
    try:
        found = resolve(host, port)
    except OSError as exc:  # socket.gaierror is one of these
        return [], (f"the name in 'provider.url' could not be looked up "
                    f"({_one_line(exc)}). Check the address and this machine's DNS.")
    addresses = []
    for entry in found or ():
        try:
            addresses.append(entry[4][0])
        except (TypeError, IndexError, KeyError):
            continue
    if not addresses:
        return [], ("the name in 'provider.url' resolved to no address at all. Check "
                    "the address and this machine's DNS.")
    return addresses, None


# ---- the three dialects ----------------------------------------------------------

def _request_body(dialect, model, system, user, context, output, ids) -> dict:
    """The body each dialect wants, before `provider.extra` is merged into it.

    `request.system` and `request.user` and nothing else: never `advert.uncut`, never
    anything else the request carries. That is guarantee G7 at the one place text
    actually leaves the machine.
    """
    if dialect == "ollama":
        options: dict = {}
        # `num_ctx` is omitted when `context_tokens` is absent, and no default is
        # invented for it: a wrong one silently truncates the request, which is the
        # whole reason layer 1 of the truncation defence exists. `settings.problems`
        # refuses `enabled: true` without it, so in practice it is always here.
        if context is not None:
            options["num_ctx"] = context
        options["num_predict"] = output
        options["temperature"] = 0
        return {
            "model": model,
            "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "format": answer_schema(ids) if ids else "json",
            "options": options,
        }
    if dialect == "openai":
        return {
            "model": model,
            "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": output,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
    return {
        "model": model,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "max_tokens": output,
        "temperature": 0,
    }


def _merge_extra(body: dict, extra, dialect: str, context) -> dict:
    """`provider.extra` over the body, at the top level only, exactly as written.

    A key whose value is `None` (YAML `null`) removes that key from the body: that is
    what lets a reader work around a server which rejects a parameter we send,
    without a code change. The four keys of `_EXTRA_RESERVED` never reach here:
    `send` refuses them before anything is built, because they are the request and
    not parameters of it.

    One rule beyond that: **explicit removal is honoured, silent loss is not.** A
    reader who writes `options: {temperature: 0.2}` meant to add a parameter, not to
    stop declaring the context, so `num_ctx` is put back into a merged `options` that
    has lost it - layer 1 of the truncation defence depends on that declaration.
    `options: null` removes `options` entirely and is honoured exactly as written.
    """
    if not isinstance(extra, dict):
        return body
    for name, value in extra.items():
        key = str(name)
        if value is None:
            body.pop(key, None)
        else:
            body[key] = value
    if dialect == "ollama" and context is not None:
        options = body.get("options")
        if isinstance(options, dict) and "num_ctx" not in options:
            # Copied, not mutated: this mapping may be the one the configuration was
            # loaded into, and `send` must not edit the operator's own document.
            merged = dict(options)
            merged["num_ctx"] = context
            body["options"] = merged
    return body


def _sent_output_limit(dialect: str, body: dict):
    """`(tokens, where)` - the longest answer the request as built actually allows.

    Read off the body after `provider.extra` has been merged into it, because that is
    the number the server will honour. `None` when the body carries no limit at all.
    Where more than one key could carry it - `max_tokens` and OpenAI's newer
    `max_completion_tokens` - the largest wins, because the question is how long an
    answer could come back.
    """
    if dialect == "ollama":
        options = body.get("options")
        value = options.get("num_predict") if isinstance(options, dict) else None
        found = _whole_or(value, None)
        return found, "options.num_predict in the request"
    best, where = None, ""
    for name in ("max_tokens", "max_completion_tokens"):
        found = _whole_or(body.get(name), None)
        if found is not None and (best is None or found > best):
            best, where = found, f"{name} in the request"
    return best, where


def _reply(dialect: str, doc: dict):
    """`(text, stopped)` from a parsed body, or `(None, "")` if it is not this
    dialect's shape at all.

    An absent text is not the same as an empty one. Absent means the body is not this
    dialect's - the symptom of a wrong `dialect` - and is `misconfigured`. An empty
    string is passed through as an `Answer`, so that the server's own stop reason
    survives and the worker can tell "stopped by length with nothing written" from
    "answered something unreadable". Deciding that here would throw it away.
    """
    text = None
    reason = None
    if dialect == "ollama":
        message = doc.get("message")
        if isinstance(message, dict):
            text = message.get("content")
        reason = doc.get("done_reason")
    elif dialect == "openai":
        choices = doc.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        if isinstance(first, dict):
            message = first.get("message")
            if isinstance(message, dict):
                text = message.get("content")
            reason = first.get("finish_reason")
    else:
        parts = doc.get("content")
        if isinstance(parts, list):
            # Every text part, in order, concatenated. Not `[0]`: a thinking block
            # first would make that the wrong text.
            pieces = [part.get("text") for part in parts
                      if isinstance(part, dict) and part.get("type") == "text"
                      and isinstance(part.get("text"), str)]
            text = "".join(pieces)
        reason = doc.get("stop_reason")
    if not isinstance(text, str):
        return None, ""
    return text, reason if isinstance(reason, str) else ""


def _count(value):
    """A token count, or None. Absent, negative, fractional or text is None.

    None and not zero: "the server did not say" and "the server said none" are
    different facts, and a stored 0 would read as the second.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _counts(dialect: str, doc: dict):
    """`(model_reported, prompt_tokens, output_tokens)`, as the server reported them.

    Three dialects, three places. Nothing here is inferred from the configuration: a
    server that answers with a different model than the one asked for is exactly what
    `ai_review.model_reported` exists to record.
    """
    model = doc.get("model")
    model = model if isinstance(model, str) else ""
    usage = doc.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    if dialect == "ollama":
        # Ollama reports its counters at the top level, not under `usage`.
        return model, _count(doc.get("prompt_eval_count")), _count(doc.get("eval_count"))
    if dialect == "openai":
        return model, _count(usage.get("prompt_tokens")), \
            _count(usage.get("completion_tokens"))
    return model, _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))


def _retry_after(value):
    """`Retry-After` in seconds when the header is sane, else None.

    Only the delay-seconds form is read. An HTTP-date is ignored rather than guessed
    at, and so is a negative, absurd or unparseable value: the worker's own backoff is
    the floor, and a header is allowed to lengthen a wait, not to invent one.
    """
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except ValueError:
        return None
    if seconds != seconds or seconds < 0 or seconds > 86400:
        return None
    return seconds


# ---- the one call ----------------------------------------------------------------

def send(provider, request, *, ids=(), env=None, transport=None, clock=None,
         resolve=None) -> Answer | Refusal:
    """Post one review to one endpoint, and never raise for a server or a network.

    `provider` is the `provider` mapping as `review.settings` leaves it in `doc`;
    `request` is a `prompt.Request`, of which exactly `request.system` and
    `request.user` are sent. `ids` are the criteria ids, used only to build the ollama
    `format` schema. `env`, `transport`, `clock` and `resolve` are the seams the tests
    need, defaulting to `os.environ`, no transport, `time.monotonic` and
    `socket.getaddrinfo`.

    Everything the operator must change is refused **before** anything is sent: the
    dialect, the address, the model, `hosted`, a key that could not be a header value,
    the key pin, an output limit whose answer could not fit under `MAX_REPLY_BYTES`
    (read off the body after the merge, not off the configuration), and a
    `provider.extra` that would rewrite the request itself rather than add a
    parameter to it.

    **Only 200 is an answer**, and the status is classified before the byte cap is
    considered, so that an error page over the cap is still read as the error it is.

    When the byte cap cuts the body, nothing is parsed and the result is
    `Answer(text="", stopped="", cut_off=True, capped=True, ...)`: `cut_off` is True
    because the answer we have is not the whole answer, and the worker records `cut_off`
    instead of parsing.
    """
    env = os.environ if env is None else env
    clock = time.monotonic if clock is None else clock
    resolve = socket.getaddrinfo if resolve is None else resolve
    start = clock()

    system = getattr(request, "system", None)
    user = getattr(request, "user", None)
    if not isinstance(system, str) or not isinstance(user, str):
        # The one thing this function raises for: a programming error on our side.
        raise TypeError(
            f"request must be the prompt.Request built by review.prompt.build(), with "
            f"text in .system and .user; it is a {type(request).__name__}.")

    # The key first, so that a redactor exists before any message is built.
    key, secrets, key_problem = _key(env)
    redact = _redactor(secrets)

    def refuse(outcome, message, status=None, retry_after=None) -> Refusal:
        """The only way a Refusal is made, so redaction cannot be forgotten."""
        return Refusal(outcome=outcome, error=_one_line(redact(message)),
                       status=status, retry_after=retry_after,
                       seconds=_took(clock, start))

    if key_problem is not None:
        return refuse("misconfigured", key_problem)

    if not isinstance(provider, dict):
        return refuse("misconfigured",
                      f"'provider' must be the group of settings under 'provider' in "
                      f"review.yaml; it is a {type(provider).__name__}.")

    dialect = provider.get("dialect")
    if dialect not in DIALECTS:
        # No default is applied here even though `settings.DEFAULT_DIALECT` exists:
        # an absent dialect is refused outright, so a server is never spoken to in a
        # guessed dialect. The disagreement between the two is recorded here and
        # decided in `settings.problems`, which requires the key once enabled.
        return refuse("misconfigured",
                      f"'provider.dialect' is not one of {', '.join(DIALECTS)}, so "
                      f"there is no way to talk to the server. Write one of them in "
                      f"review.yaml: ollama for an Ollama server, openai for OpenAI "
                      f"or a server that copies its interface, anthropic for "
                      f"Anthropic.")

    url = provider.get("url")
    if not isinstance(url, str) or not url.strip():
        return refuse("misconfigured",
                      "'provider.url' is empty, so there is nowhere to send a review. "
                      "Write the address of the model's server, starting with http:// "
                      "or https://.")
    url = url.strip()
    try:
        parts = urlsplit(url)
        host, port, scheme = parts.hostname, parts.port, parts.scheme
        credentialled = parts.username is not None or parts.password is not None
    except ValueError:
        host, port, scheme = None, None, None
        credentialled = "@" in url
    # The address itself is never repeated in a message: it is read from a file edited
    # in a browser, and `settings.py` refuses a credential in it for the same reason.
    if credentialled:
        return refuse("misconfigured",
                      "'provider.url' carries a user name or password before the host "
                      "(user:password@host). Remove it from the address. " + _PIN_RULE)
    if scheme not in ("http", "https") or not host:
        return refuse("misconfigured",
                      "'provider.url' is not an http:// or https:// address with a "
                      "host in it (it is not repeated here, in case it carries a "
                      "password). Write the full address of the model's server.")

    model = provider.get("model")
    if not isinstance(model, str) or not model.strip():
        return refuse("misconfigured",
                      "'provider.model' is empty. Write the name of the model exactly "
                      "as the server knows it.")
    model = model.strip()

    hosted = provider.get("hosted")
    if not isinstance(hosted, bool):
        return refuse("misconfigured",
                      f"'provider.hosted' must be true or false; it is a "
                      f"{type(hosted).__name__}. It says whether the model runs on "
                      f"your own network (false) or is a service on the internet "
                      f"(true), and it decides where your brief and the adverts may "
                      f"go.")
    if hosted and scheme != "https":
        return refuse("misconfigured",
                      f"'provider.hosted' is true and 'provider.url' starts with "
                      f"{scheme}://, which would send your brief and every advert "
                      f"across the internet unencrypted. Use the https:// address of "
                      f"the service.")

    output = _whole_or(provider.get("max_output_tokens"), DEFAULT_MAX_OUTPUT_TOKENS)

    # The address is built here, before the pin, because **the pin must compare the
    # host httpx will actually connect to** and not the text in the file. Anything
    # else is bypassable: see `_ascii_lower`.
    endpoint = url.rstrip("/") + _PATHS[dialect]
    try:
        wire = _ascii_lower(httpx.URL(endpoint).host)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        wire = ""
    if not wire:
        return refuse("misconfigured",
                      "the host in 'provider.url' could not be read as an address to "
                      "connect to (it is not repeated here, in case it carries a "
                      "password). Write the full address of the model's server.")

    if key:
        pinned = _wire_host(env.get(_KEY_HOST_VAR) or "")
        if not pinned or pinned != wire:
            where = f"'{pinned}'" if pinned else "not set"
            return refuse("misconfigured",
                          f"a key is configured in {_KEY_VAR} or {_KEY_FILE_VAR}, but "
                          f"{_KEY_HOST_VAR} is {where} and the host 'provider.url' "
                          f"would connect to is '{wire}'. " + _PIN_RULE)

    if not hosted:
        probe_port = port or (443 if scheme == "https" else 80)
        addresses, problem = _addresses(host, probe_port, resolve)
        if problem is not None:
            return refuse("unreachable", problem)
        for address in addresses:
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError:
                # Fail closed: an address that cannot be read is one that cannot be
                # cleared.
                return refuse("misconfigured",
                              f"'provider.hosted' is false, and one address the host "
                              f"resolves to could not be read as an address, so it "
                              f"could not be checked. Nothing was sent. "
                              f"{LOCAL_ONLY_LIMIT}")
            # `is_global`, not `is_private`: the ranges that are neither - 100.64/10
            # among them, which is what a tailnet uses - are not on the public
            # internet, and refusing them would refuse the very network this is for.
            #
            # And an IPv6 address can carry a global IPv4 one inside it: 6to4
            # (2002::/16) and Teredo (2001::/32) are not themselves `is_global`, so
            # the check above clears them while a packet to one leaves the network.
            # `::ffff:8.8.8.8` is already refused, so letting these through would be
            # an odd asymmetry. Obscure, but exact and cheap.
            embedded = []
            if isinstance(parsed, ipaddress.IPv6Address):
                if parsed.sixtofour is not None:
                    embedded.append(parsed.sixtofour)
                if parsed.teredo is not None:
                    embedded.extend(parsed.teredo)
            if any(inner.is_global for inner in embedded):
                return refuse("misconfigured",
                              f"'provider.hosted' is false, which means the model is "
                              f"on your own network, but the host in 'provider.url' "
                              f"resolves to {address}, which carries a public "
                              f"internet address inside it (6to4 or Teredo). Nothing "
                              f"was sent. Set hosted: true if that address really is "
                              f"the service you mean to use. {LOCAL_ONLY_LIMIT}")
            if parsed.is_global:
                return refuse("misconfigured",
                              f"'provider.hosted' is false, which means the model is "
                              f"on your own network, but the host in 'provider.url' "
                              f"resolves to {address}, which is on the public "
                              f"internet. Nothing was sent. Set hosted: true if that "
                              f"address really is the service you mean to use. "
                              f"{LOCAL_ONLY_LIMIT}")

    extra = provider.get("extra")
    reserved = [name for name in _EXTRA_RESERVED
                if isinstance(extra, dict) and name in extra]
    if reserved:
        return refuse("misconfigured",
                      f"'provider.extra' sets {', '.join(reserved)}, which is not a "
                      f"parameter of the request but the request itself. Those four - "
                      f"{', '.join(_EXTRA_RESERVED)} - are built from the brief, the "
                      f"criteria and the advert, which is what the three previews of a "
                      f"request show you, and what the stored review says was sent; "
                      f"replacing one there would make all of those untrue. Remove it "
                      f"from extra (setting it to null is refused too). Every other "
                      f"key, 'options' and 'format' included, is sent as written.")

    context = _whole_or(provider.get("context_tokens"), None)
    body = _request_body(dialect, model, system, user, context, output, tuple(ids))
    body = _merge_extra(body, extra, dialect, context)

    # Prevented, not detected: a request whose longest allowed answer could not fit
    # under our reply cap is refused before anything is sent, in the same discipline
    # as the three truncation layers.
    #
    # **Checked on the body, after the merge, and not on `provider.max_output_tokens`
    # alone.** It was checked on the configured value, and `extra: {max_tokens: 4000}`
    # and `extra: {options: {num_predict: 4000}}` were both sent while the same number
    # written in `provider.max_output_tokens` was refused - so the prevention layer
    # was bypassable from the file it is meant to protect.
    limit, where = _sent_output_limit(dialect, body)
    largest = (limit or 0) * _CHARS_PER_TOKEN + _ENVELOPE_BYTES
    if limit is not None and largest > MAX_REPLY_BYTES:
        allowed = int((MAX_REPLY_BYTES - _ENVELOPE_BYTES) / _CHARS_PER_TOKEN)
        return refuse("misconfigured",
                      f"the longest answer this request allows is {limit} tokens "
                      f"({where}), whose answer could not fit in the "
                      f"{MAX_REPLY_BYTES} bytes of reply this program reads back (at "
                      f"three characters a token, plus {_ENVELOPE_BYTES} bytes of "
                      f"envelope, that is {int(largest)}). Lower "
                      f"provider.max_output_tokens - or whatever in 'provider.extra' "
                      f"overrides it - to {allowed} or less.")
    # A body with no output limit at all is the one case this cannot prevent:
    # `extra: {options: null}` or `extra: {max_tokens: null}` removes ours, the
    # server's own default then decides, and the byte cap detects an answer that runs
    # past it instead. That is explicit removal, which this module honours as written
    # (see `_merge_extra`), so it is recorded here rather than refused.

    try:
        content = json.dumps(body, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return refuse("misconfigured",
                      f"the request could not be written as JSON, which means "
                      f"'provider.extra' holds a value that cannot be sent "
                      f"({_one_line(exc)}). Write plain text, numbers, true/false or "
                      f"lists there.")

    headers = {"Content-Type": "application/json"}
    if dialect == "anthropic":
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if key:
            headers["x-api-key"] = key
    elif key:
        # `Authorization: Bearer` for openai AND for ollama. An Ollama behind an
        # authenticating proxy is a real setup; the host pin above is what bounds
        # where the key may go, so refusing to carry it here would buy nothing.
        headers["Authorization"] = f"Bearer {key}"

    budget = _number_or(provider.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS)
    deadline = start + budget
    client_args = {} if transport is None else {"transport": transport}
    status = None          # None until the headers arrive
    retry_header = None
    buffer = bytearray()
    capped = False
    overran = False        # OUR deadline, not httpx's
    watchdog = {"fired": False}

    def by_status(code) -> Refusal:
        """The refusal for a status that is not 200, from the bytes already read.

        **One function, three callers**: the ordinary path, our own deadline, and a
        read that failed while the body was still arriving. The third is why it
        exists. A 503 carrying `Retry-After: 30` whose twelve-byte body arrived one
        byte at a time was reported as `timeout` - which spends one of the posting's
        three attempts and throws the `Retry-After` away, making a busy endpoint look
        like a bad posting. Once the status is known, the status decides, whatever
        went wrong afterwards.
        """
        said = _body_detail(redact, buffer, capped, secrets)
        if code in (429, 503):
            return refuse("busy",
                          f"the server answered {code}: it is busy, or it is rate "
                          f"limiting us. Nothing here needs changing; the review is "
                          f"tried again later.",
                          status=code, retry_after=_retry_after(retry_header))
        if code >= 500:
            return refuse("refused",
                          f"the server answered {code}, which means it is broken "
                          f"right now rather than that anything here is wrong. It "
                          f"said: {said}", status=code)
        # **Only 200 is an answer**, in ONE branch and not two. It was written as two
        # - a 2xx-that-is-not-200 branch followed by a `status != 200` catch-all - and
        # a mutation proved that redundant: deleting the first left the outcome
        # unchanged, so the rule could be half removed with the suite green. One
        # branch, one place to get it wrong, and the band only chooses the sentence.
        if 200 < code < 300:
            # A 202 means "queued, this is not it" and a 206 is a fragment. Parsed as
            # a whole review, a fragment fails in `prompt.parse` as `unreadable`,
            # which blames the model and spends three of the posting's attempts,
            # while refusing it here names the status and the operator can act.
            # Accepting misattributes; refusing says what happened.
            tail = ("so what came back is not a whole answer: it means the request "
                    "was accepted to be done later, or that only part of the reply "
                    "was sent. A proxy or a gateway in front of the model can answer "
                    "this way; check 'provider.url' and 'provider.dialect'.")
        else:
            # Every 4xx this feature can produce is something the operator must
            # change: a wrong key, a wrong path, a model the server does not have, a
            # body it rejects. `refused` is reserved for "the server is broken right
            # now", which is a 5xx and was handled above. A 1xx that reached here is
            # no answer either.
            tail = (f"which is something to change here rather than a fault of the "
                    f"server: check 'provider.url', 'provider.model', "
                    f"'provider.dialect' and the key named by {_KEY_VAR}. It said: "
                    f"{said}")
        return refuse("misconfigured", f"the server answered {code}, {tail}",
                      status=code)

    def timed_out() -> Refusal:
        return refuse("timeout",
                      f"the server did not finish answering within the {budget:g} "
                      f"seconds allowed by 'provider.timeout_seconds', so the reply "
                      f"was given up. Raise it, or use a smaller model.",
                      status=status)

    client = httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                 # No compression, asked for and enforced below. A model server has
                 # no reason to compress a two-kilobyte JSON reply, and accepting it
                 # would mean reading a stream whose decoded size we do not control.
                 "Accept-Encoding": "identity"},
        # A redirect is not followed, ever: it could hand the key to whatever host it
        # names, and the request would still succeed.
        follow_redirects=False,
        # Deliberate. With trust_env=True httpx reads HTTPS_PROXY, ALL_PROXY,
        # NO_PROXY, SSL_CERT_FILE and .netrc from the environment, and on a machine
        # where any of those is set every request - and the key with it - would go
        # through a third party whose reply still parses.
        trust_env=False,
        timeout=httpx.Timeout(connect=min(budget, _CONNECT_CEILING),
                              read=budget, write=budget, pool=budget),
        **client_args)
    # **The watchdog, and what it is for.** `client.stream()` does not return until
    # the response headers are complete, so no check of ours can run during the
    # header phase - and httpx's read timeout bounds the pause between two bytes, not
    # the total. Measured: a server sending one header line every 0.3 s ran for
    # 6.03 s against a budget of 1 s, and with more lines it is unbounded. A timer
    # that closes the client is the only thing that ends that, because the read is
    # blocked in the socket; the blocked read then fails and the clock decides what to
    # call it. Cancelled in `finally`, so it cannot fire after a normal return.
    alarm = threading.Timer(budget, _shut, args=(client, watchdog))
    alarm.daemon = True
    try:
        alarm.start()
        with client:
            with client.stream("POST", endpoint, content=content,
                               headers=headers) as response:
                status = response.status_code
                # Read before the body, so that a reply which never finishes still
                # carries the server's own Retry-After into `by_status`.
                retry_header = response.headers.get("Retry-After")
                if 300 <= status < 400:
                    # The target is not named: it came from the server, and it would
                    # be attacker-controlled text on a page with no login in front of
                    # it.
                    return refuse(
                        "misconfigured",
                        "the server answered with a redirect, which was not followed: "
                        "a redirect can move a request, and the key with it, to "
                        "another host. Write the address the endpoint is really at in "
                        "'provider.url'.", status=status)
                encoding = (response.headers.get("Content-Encoding") or "").strip()
                if encoding and _ascii_lower(encoding) != "identity":
                    # Refused whatever the status is, and that costs something: a
                    # gzipped 503 is reported as `misconfigured` rather than `busy`,
                    # so its Retry-After is lost. Both consume no attempt, so the
                    # accounting is unharmed, and the alternative - decoding it to
                    # find out - is the one thing that makes the deadline and the cap
                    # uncheckable. `iter_bytes()` yields only decoded output, so a raw
                    # chunk that decodes to nothing never reaches the check below:
                    # measured at 6.23 s against a budget of 1 s through deflate.
                    return refuse(
                        "misconfigured",
                        f"the server answered {status} with its reply compressed "
                        f"({_detail(redact, encoding, 40)}), although this program "
                        f"asked for no compression. It was not read: a compressed "
                        f"reply cannot be measured against the time and size limits "
                        f"before it is decompressed. A proxy in front of the model is "
                        f"the usual cause; check 'provider.url'.", status=status)
                # `iter_raw`, not `iter_bytes`: the deadline and the cap must count
                # the bytes on the wire, which is what they are there to bound.
                #
                # **And this is unobservable today, with the proof rather than a
                # sample of it:** the only encoding that reaches here is identity or
                # none, every other one having been refused above without being read,
                # and for those two the raw stream and the decoded stream are the
                # same bytes. So no test can tell this line from `iter_bytes()`, a
                # green suite is not evidence that it is doing work, and it is not
                # dead weight either - it is what keeps the two limits counting wire
                # bytes if the refusal above is ever relaxed. The mutation to
                # `iter_bytes()` survives on purpose, for that reason: while every
                # other encoding is refused, no test can tell the two apart.
                for chunk in response.iter_raw():
                    # Checked on EVERY chunk, for the same reason the watchdog exists.
                    if clock() >= deadline:
                        overran = True
                        break
                    buffer += chunk
                    if len(buffer) > MAX_REPLY_BYTES:
                        del buffer[MAX_REPLY_BYTES:]
                        capped = True
                        break
    except httpx.TimeoutException as exc:
        if status is not None and status != 200:
            return by_status(status)
        if isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout)):
            # Not `timeout`, deliberately, although that is the obvious reading. A
            # tailnet node that is off drops the SYN, which is exactly a connect
            # timeout; calling that a failure of the posting would spend its three
            # attempts and lose it for ever on the automatic path. It is the
            # endpoint's fault, so it consumes none.
            return refuse("unreachable",
                          f"the server at the address in 'provider.url' did not "
                          f"answer the connection within "
                          f"{min(budget, _CONNECT_CEILING):g} seconds. Check that it "
                          f"is running and that this machine can reach it.")
        return timed_out()
    except httpx.InvalidURL as exc:
        return refuse("misconfigured",
                      f"'provider.url' could not be used as an address "
                      f"({_one_line(exc)}). Write the full address of the model's "
                      f"server, starting with http:// or https://.")
    except (httpx.HTTPError, OSError) as exc:
        if status is not None and status != 200:
            return by_status(status)
        if watchdog["fired"] or clock() >= deadline:
            return timed_out()
        # A connect error, a DNS failure at request time, a reset connection, a TLS
        # failure: the endpoint, not this posting, so it consumes no attempt.
        return refuse("unreachable",
                      f"the server at the address in 'provider.url' could not be "
                      f"reached ({type(exc).__name__}: {_detail(redact, exc, 120)}). "
                      f"Check that it is running and that this machine can reach it.")
    except Exception:
        # Only the watchdog can get us here: it closes a socket another thread is
        # reading, and what that raises is not promised by httpx. A real bug must
        # stay loud, so anything else is re-raised.
        if watchdog["fired"] or clock() >= deadline:
            return timed_out()
        raise
    finally:
        alarm.cancel()

    took = _took(clock, start)
    # **The status is classified first, and the byte cap second.** The other way
    # round - which this file did until it was measured - a 401, 404, 429, 500 or 503
    # whose error page runs past 8 kB came back as `Answer(capped=True,
    # cut_off=True)`, and a WAF or proxy error page over 8 kB is ordinary. Both
    # consequences are the misattribution this whole module exists to prevent: a 401
    # from a wrong key would spend all three of the posting's attempts and tell the
    # operator the model's answer was cut off, and a 503 would never reach the
    # worker's backoff, so it would keep calling while the server rate-limited it.
    if status != 200:
        return by_status(status)
    if overran:
        return timed_out()

    if capped:
        return Answer(text="", stopped="", cut_off=True, capped=True, status=status,
                      seconds=took, model_reported="", prompt_tokens=None,
                      output_tokens=None)

    try:
        doc = json.loads(_text(buffer))
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        return refuse("misconfigured", _wrong_shape(dialect, "is not a JSON object"),
                      status=status)
    text, stopped = _reply(dialect, doc)
    if text is None:
        return refuse("misconfigured",
                      _wrong_shape(dialect, f"holds no answer where the {dialect} "
                                            f"dialect puts one"),
                      status=status)
    reported, prompt_tokens, output_tokens = _counts(dialect, doc)
    return Answer(text=text, stopped=stopped,
                  cut_off=stopped.strip().casefold() == _LENGTH_REASON[dialect],
                  capped=False, status=status, seconds=took,
                  model_reported=reported, prompt_tokens=prompt_tokens,
                  output_tokens=output_tokens)


def _wrong_shape(dialect: str, what: str) -> str:
    """The message for a 200 that is not this dialect's shape, naming the dialect.

    A reply of the wrong shape is the symptom of a wrong `provider.dialect`, which is
    the one mistake `config/review.example.yaml` warns about in those words, so the
    message says so and names what is configured.
    """
    return (f"the server answered successfully, but the reply {what}. That is what a "
            f"wrong 'provider.dialect' looks like, and it is set to '{dialect}'. "
            f"Check which of {', '.join(DIALECTS)} the server at 'provider.url' "
            f"speaks.")


def _text(buffer: bytearray) -> str:
    """The bytes read, as text. Never raises: a reply is not promised to be UTF-8."""
    return bytes(buffer).decode("utf-8", "replace")


def _shut(client, flag) -> None:
    """Close the client from the watchdog's thread, so a blocked read fails.

    Whatever goes wrong here is swallowed: an exception in a timer thread would be
    printed to standard error by `threading`, and this module writes nowhere.
    """
    flag["fired"] = True
    try:
        client.close()
    except Exception:
        pass


def _took(clock, start) -> float:
    """How long this took, in seconds, and never negative."""
    return round(max(0.0, clock() - start), 3)


def _key(env):
    """`(key, secrets, problem)` from the environment.

    `VEDETTA_AI_API_KEY` first, stripped; else the file named by
    `VEDETTA_AI_API_KEY_FILE`, with trailing whitespace and newlines removed; else
    there is no key. `secrets` is every exact string the redactor must replace - the
    key, and separately the file's whole contents, which may differ from the key by
    the whitespace that was stripped off it. A file that cannot be read is a problem
    naming the variable, never the contents.
    """
    raw = env.get(_KEY_VAR)
    if isinstance(raw, str) and raw.strip():
        key = raw.strip()
        return key, [raw, key], _unusable_key(key, _KEY_VAR)
    path = env.get(_KEY_FILE_VAR)
    if not isinstance(path, str) or not path.strip():
        return "", [], None
    try:
        with open(path.strip(), "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError as exc:
        return "", [], (
            f"the key file named by {_KEY_FILE_VAR} could not be read "
            f"({exc.strerror or type(exc).__name__}). Nothing was sent. Check the "
            f"path and that the file can be read by the user this program runs as.")
    except UnicodeDecodeError:
        return "", [], (
            f"the key file named by {_KEY_FILE_VAR} is not UTF-8 text, so no key "
            f"could be read from it. Nothing was sent. Write the key as text, with "
            f"nothing else in the file.")
    # Trailing only: an editor's newline is not part of the key. Leading whitespace is
    # left as written rather than guessed away - and `_unusable_key` refuses it, so it
    # cannot be sent either.
    key = content.rstrip()
    if not key:
        # Not "no key": someone who set the variable meant a key, and sending the
        # request without one would be exactly the silence this project refuses.
        return "", [content], (
            f"the key file named by {_KEY_FILE_VAR} holds no key - it is empty, or "
            f"only spaces and newlines. Nothing was sent. Write the key in it, or "
            f"unset the variable if this endpoint needs no key.")
    return key, [content, key], _unusable_key(key, _KEY_FILE_VAR)


def _unusable_key(key: str, variable: str):
    """A problem if the key cannot be an HTTP header value, else None.

    **Printable ASCII only, and this closes two holes that are both silent.** A key
    with a newline in it - two lines in a key file, which is an ordinary mistake -
    reached h11, which refused it with `LocalProtocolError: Illegal header value
    b'Bearer sk-line-one\\nsk-line-two'`. That is a **bytes repr**: the newline is in
    the message as the two characters backslash and n, so the exact substring the
    redactor replaces is not there, and the whole key was stored in `Refusal.error`
    and shown on a page with no login, labelled `unreachable`. A key with a non-ASCII
    character was worse: httpx raised `UnicodeEncodeError` straight out of `send`,
    breaking its promise never to raise for anything a server or a network can do -
    in the worker, an unhandled exception in a daemon thread.

    So the key is checked before it can reach either, and the message names the
    variable only: never the contents, never the length, and never which character was
    wrong, because all three are the key in instalments.
    """
    if all("\x21" <= char <= "\x7e" for char in key):
        return None
    return (f"the key in {variable} holds a character that cannot be sent in a "
            f"request header - a space, a line break, or something outside printable "
            f"ASCII. Nothing was sent, and the key is not repeated here. A key file "
            f"with two lines in it is the usual cause; write the key on one line, "
            f"with nothing else in the file.")
