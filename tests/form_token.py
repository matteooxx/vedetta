"""POST to the web interface as its own forms do: with the session's form token.

Every POST of the interface is refused without the token (ADR-0023), and the guard
enforces when `interface.cross_site_guard` is absent, which is the case in the test
configurations. A test that POSTs on purpose goes through `post` below, so the suite
keeps running with the guard enforcing and a test that expects some other refusal
still sees it.

A module of its own rather than a fixture in `conftest.py`: it holds no state, and a
test that wants to see the refusal simply calls `client.post` itself.
"""
from __future__ import annotations

# A known value, put into the test client's session, so a test needs no rendered page
# to read a token from.
TOKEN = "a-form-token-for-the-tests"


def _names():
    # Imported when used, not at import time: the test modules reload
    # `vedetta.web.app` against their own environment first.
    from vedetta.web import app as app_module
    return app_module.FORM_TOKEN_SESSION_KEY, app_module.FORM_TOKEN_FIELD


def give_token(client) -> str:
    """Put the session's token into this client's session, keeping one already there
    (a page rendered earlier may have made it), and return it."""
    key, _ = _names()
    with client.session_transaction() as session:
        token = session.get(key) or TOKEN
        session[key] = token
    return token


def post(client, url, data=None, **kwargs):
    """`client.post(url, data=..., **kwargs)` with the form token added to the body."""
    _, field = _names()
    token = give_token(client)
    form = dict(data or {})
    form[field] = token
    return client.post(url, data=form, **kwargs)
