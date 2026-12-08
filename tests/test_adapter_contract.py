"""The adapter contract, checked for every entry in ``run.ADAPTERS``.

``Adapter.fetch`` is not abstract: it raises NotImplementedError and nothing checks
that a subclass keeps the signature. A badly spelt parameter would only break at
runtime, on a real source. Parametrising over ``ADAPTERS`` itself means a new adapter
joins this test the moment it joins the dictionary.
"""
from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

import httpx
import pytest

from vedetta.adapters import base as base_mod
from vedetta.adapters.base import DEFAULT_IDENTITY, IDENTITIES, AdapterError
from vedetta.run import ADAPTERS

REQUIRED = ("source", "known_keys", "detail_budget", "progress")


@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_the_registry_key_is_the_adapters_platform(key, cls):
    assert key == cls.platform


@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_fetch_accepts_the_four_arguments_the_runner_passes(key, cls):
    params = inspect.signature(cls.fetch).parameters
    missing = [name for name in REQUIRED if name not in params]
    assert not missing, f"{cls.__name__}.fetch lacks {missing}; has {list(params)}"


@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_an_adapter_is_built_with_no_arguments(key, cls):
    """run.py and web/app.py both call ``adapter_cls()``."""
    assert cls() is not None


@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_params_is_a_frozenset_of_names(key, cls):
    """configstore validates the watchlist against it, per platform."""
    assert isinstance(cls.params, frozenset)
    assert all(isinstance(name, str) and name for name in cls.params)


@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_every_adapter_declares_identify_as(key, cls):
    """(f) ADR-0019. Declared on the base; an adapter with parameters of its own adds
    them to the base's set. Replacing it instead would make the watchlist refuse
    `identify_as` on that platform as a foreign key."""
    assert "identify_as" in cls.params


# One source every adapter can read far enough to send a request: Workday needs the
# endpoint, the sitemap adapter the pattern, Eightfold the domain, the other two the
# identifier. Eightfold builds its address from the identifier and never reads the
# endpoint, so the Workday one here costs it nothing.
CONTRACT_SOURCE = {"identifier": "acme",
                   "endpoint": "https://x.invalid/wday/cxs/acme/site/jobs",
                   "job_url_pattern": "/job/", "domain": "acme.invalid"}


@pytest.mark.parametrize("profile", sorted(IDENTITIES))
@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_every_request_goes_out_under_the_sources_profile(key, cls, profile,
                                                           monkeypatch):
    """(g) What reaches the wire, per adapter and per profile, through the real
    `client()`: `httpx.Client` is patched to carry a MockTransport answering 404 to
    everything, which every adapter turns into an AdapterError on its first request.
    `client` itself is never replaced, or the note under test would be bypassed."""
    sent: list[httpx.Request] = []

    def answer(request):
        sent.append(request)
        return httpx.Response(404)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real(
        *a, transport=httpx.MockTransport(answer), **kw))

    adapter = cls()
    with pytest.raises(AdapterError):
        adapter.fetch({**CONTRACT_SOURCE, "identify_as": profile})

    assert sent, (
        f"{cls.__name__} sent no request at all, so nothing here was tested. Either "
        f"CONTRACT_SOURCE needs extending for this adapter, or `identify` was not "
        f"called before `client()` and the client was refused")
    agents = {r.headers["user-agent"] for r in sent}
    assert agents == {IDENTITIES[profile]}, (
        f"{cls.__name__} under '{profile}' sent {agents}")
    noted = [n for n in adapter.notes if IDENTITIES[profile] in n]
    if profile == DEFAULT_IDENTITY:
        assert adapter.notes == [], "the default profile leaves no note"
    else:
        assert len(noted) == 1 and f"'{profile}'" in noted[0], (
            f"exactly one note naming '{profile}' and the string sent: {adapter.notes}")


def test_run_uses_the_registry_itself_not_a_copy():
    """The registry lives in ``vedetta.adapters``; run.py, web/app.py and the tests
    reach it as ``run.ADAPTERS``. Tests replace entries in that dictionary with
    ``monkeypatch.setitem``. Were ``run.ADAPTERS`` a copy, those tests would keep
    passing while patching a dictionary ``poll`` never reads."""
    from vedetta import adapters, configstore, run
    assert run.ADAPTERS is adapters.ADAPTERS
    assert configstore.ADAPTERS is adapters.ADAPTERS


# --------------------------------------------------------------------------------
# What the adapters do with an answer of the wrong shape, an empty one, and what they
# may import. No network: every request goes to a stand-in transport, and the
# retrying sleeps are stubbed (as tests/test_greenhouse_smartrecruiters_fetch.py does).

@pytest.fixture(autouse=False)
def no_sleep(monkeypatch):
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: None)


def _serve(adapter, answer):
    """Install a stand-in transport that records every request and answers with
    ``answer(request)``. Returns the list of requests seen."""
    sent: list[httpx.Request] = []

    def handler(request):
        sent.append(request)
        return answer(request)

    adapter.transport = httpx.MockTransport(handler)
    return sent


def _refuse_connection(request):
    raise httpx.ConnectError("stand-in: connection refused", request=request)


WRONG_SHAPES = {
    "200 {}": lambda r: httpx.Response(200, json={}),
    "200 []": lambda r: httpx.Response(200, json=[]),
    "200 not JSON": lambda r: httpx.Response(200, text="<html>not json</html>"),
    "404": lambda r: httpx.Response(404),
    "ConnectError": _refuse_connection,
}


@pytest.mark.parametrize("shape", sorted(WRONG_SHAPES))
@pytest.mark.parametrize("key,cls", sorted(ADAPTERS.items()))
def test_an_answer_of_the_wrong_shape_raises_and_never_returns(key, cls, shape,
                                                              no_sleep):
    adapter = cls()
    sent = _serve(adapter, WRONG_SHAPES[shape])
    # AdapterError for every shape, so that a crash for the wrong reason after the
    # first request cannot pass. The exception is `[]`: the plan's Step 2 expected an
    # AttributeError on three adapters there (`[].get`), which the runner records as
    # an error. Steps 3 and 5 may narrow it to AdapterError alone.
    expected = ((AdapterError, AttributeError) if shape == "200 []"
                else AdapterError)
    with pytest.raises(expected):
        result = adapter.fetch(dict(CONTRACT_SOURCE))
        pytest.fail(f"{cls.__name__} returned {result!r} for {shape} instead of "
                    f"raising")
    assert sent, f"{cls.__name__} sent no request, so {shape} tested nothing"


# The well-formed empty answer of each platform. Sitemap is left out on purpose: a
# sitemap with no URL matching the pattern raises by design (sitemap.py, where it
# raises "no URL matching"), so it has no valid-empty case.
EMPTY_LISTING = {
    "greenhouse": {"jobs": []},
    "ashby": {"jobs": []},
    "eightfold": {"status": 200, "error": {"message": "", "body": ""},
                  "data": {"positions": [], "count": 0}, "metadata": None},
    "smartrecruiters": {"content": [], "totalFound": 0},
    "workday": {"jobPostings": [], "total": 0},
}


@pytest.mark.parametrize("key,cls", [(k, c) for k, c in sorted(ADAPTERS.items())
                                     if k in EMPTY_LISTING])
def test_a_valid_empty_listing_returns_an_empty_list(key, cls, no_sleep):
    adapter = cls()
    sent = _serve(adapter, lambda r: httpx.Response(200, json=EMPTY_LISTING[key]))
    assert adapter.fetch(dict(CONTRACT_SOURCE)) == []
    assert sent, f"{cls.__name__} sent no request, so nothing was tested"


def test_every_platform_but_the_sitemap_has_an_empty_case():
    """So a new adapter must either get an empty shape above or be excluded here, in
    writing, with a reason."""
    assert set(ADAPTERS) - set(EMPTY_LISTING) == {"sitemap"}


ADAPTERS_DIR = Path(base_mod.__file__).parent


def _foreign_imports(path: Path) -> list[str]:
    """Every import in the module, at any depth, that is not the standard library,
    httpx, or a sibling in this package (a relative import one level up)."""
    # sqlite3 is the stdlib's database driver: "no database" covers it. importlib and
    # the dynamic forms below would reach anything the static check refuses.
    allowed = (set(sys.stdlib_module_names) - {"sqlite3", "importlib"}) | {"httpx"}
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            fn = node.func
            if ((isinstance(fn, ast.Name) and fn.id == "__import__")
                    or (isinstance(fn, ast.Attribute) and fn.attr == "import_module")):
                found.append("dynamic import")
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names
                      if a.name.split(".")[0] not in allowed]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if (node.module or "").split(".")[0] not in allowed:
                    found.append(node.module or "")
            elif node.level > 1:
                found.append("." * node.level + (node.module or ""))
    return found


@pytest.mark.parametrize("path", sorted(ADAPTERS_DIR.glob("*.py")),
                         ids=lambda p: p.name)
def test_an_adapter_module_imports_only_stdlib_httpx_and_its_siblings(path):
    assert _foreign_imports(path) == []


def test_the_import_check_itself_refuses_what_it_should(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("from .. import db\nimport yaml\nfrom vedetta import run\n"
                   "import os\nfrom .base import Adapter\nfrom . import ADAPTERS\n"
                   "import importlib\n__import__('x')\nimport sqlite3\n"
                   "from importlib import import_module\n")
    found = _foreign_imports(bad)
    for what in ("..", "yaml", "vedetta", "importlib", "sqlite3", "dynamic import"):
        assert what in found, (what, found)
    assert "os" not in found and "" not in found


# The all-keyless shape: every record lacks its key. Before the keyless rule
# Greenhouse returned items keyed "None", SmartRecruiters returned [] (read as an
# empty employer), and Workday keyed a missing title "None" and skipped an empty one.
# Workday's listing is a POST answered here with the same page every time; shorter
# than one page, it is read once.
KEYLESS = {
    "eightfold": {"status": 200, "error": {"message": "", "body": ""},
                  "data": {"positions": [{"name": "Role A"},
                                         {"name": "Role B", "displayJobId": "R-1"}],
                           "count": 2}, "metadata": None},
    "greenhouse": {"jobs": [{"title": "Role A"}, {"title": "Role B"}]},
    "smartrecruiters": {"content": [{"name": "Role A"}, {"name": "Role B"}],
                        "totalFound": 2},
    "workday": {"jobPostings": [{"title": None}, {"title": ""}], "total": 2},
}


@pytest.mark.parametrize("key", sorted(KEYLESS))
def test_a_response_where_every_record_lacks_its_key_raises(key, no_sleep):
    adapter = ADAPTERS[key]()
    sent = _serve(adapter, lambda r: httpx.Response(200, json=KEYLESS[key]))
    try:
        result = adapter.fetch(dict(CONTRACT_SOURCE))
    except AdapterError as exc:
        # The all-keyless failure itself, not another AdapterError on the way to it:
        # the adapters' messages share these words.
        assert "came without" in str(exc), str(exc)
        assert sent
        if key == "workday":
            # One page, shorter than PAGE: one listing POST, and no advert asked for.
            assert [r.method for r in sent] == ["POST"], [
                (r.method, str(r.url)) for r in sent]
        return
    pytest.fail(f"{key} returned {[p.platform_key for p in result]} instead of "
                f"raising on a response with no record keyed")
