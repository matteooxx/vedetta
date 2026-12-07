"""The adapter contract, checked for every entry in ``run.ADAPTERS``.

``Adapter.fetch`` is not abstract: it raises NotImplementedError and nothing checks
that a subclass keeps the signature. A badly spelt parameter would only break at
runtime, on a real source. Parametrising over ``ADAPTERS`` itself means a new adapter
joins this test the moment it joins the dictionary.
"""
from __future__ import annotations

import inspect

import httpx
import pytest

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
# endpoint, the sitemap adapter the pattern, the other two the identifier.
CONTRACT_SOURCE = {"identifier": "acme",
                   "endpoint": "https://x.invalid/wday/cxs/acme/site/jobs",
                   "job_url_pattern": "/job/"}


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
