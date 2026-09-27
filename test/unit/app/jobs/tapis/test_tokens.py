"""Unit tests for galaxy.jobs.runners.util.tapis.tokens -- no Galaxy, no network.

OIDCTokenSource talks to Galaxy's AuthnzManager by duck-typing, so the contract
is only enforced here. The refresh-result key name in particular is easy to get
wrong and fails silently: an unrecognized key just means the re-auth signal is
never seen and a stale token is handed to a live submit.
"""

from __future__ import annotations

import types

import pytest

from galaxy.jobs.runners.util.tapis.tokens import (
    OIDCTokenSource,
    TapisTokenError,
)

PROVIDER = "tapis"


class FakeAuthnz:
    """Stands in for galaxy.authnz.managers.AuthnzManager.

    ``refresh_expiring_oidc_tokens_for_provider`` returns a RefreshResult, which
    is a TypedDict -- i.e. a plain dict at runtime.
    """

    def __init__(self, result):
        self.result = result
        self.calls = 0

    def refresh_expiring_oidc_tokens_for_provider(self, trans, auth):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _auth(access_token: str = "jwt-value"):
    return types.SimpleNamespace(
        provider=PROVIDER,
        uid="alice",
        extra_data={"access_token": access_token},
    )


def _user(auth=None):
    return types.SimpleNamespace(social_auth=[auth] if auth is not None else [])


def _source(authnz):
    return OIDCTokenSource(trans=object(), authnz_manager=authnz, provider=PROVIDER)


def test_reauthentication_required_is_surfaced_as_a_token_error():
    # The key is "reauthentication_required" (galaxy.authnz.managers.RefreshResult).
    # Reading any other key silently returns a stale token instead of failing.
    authnz = FakeAuthnz({"refreshed": False, "reauthentication_required": True})

    with pytest.raises(TapisTokenError) as exc:
        _source(authnz).get_user_token(_user(_auth()))

    assert exc.value.code == TapisTokenError.REFRESH_FAILED


def test_healthy_refresh_returns_the_stored_access_token():
    authnz = FakeAuthnz({"refreshed": True, "reauthentication_required": False})

    token = _source(authnz).get_user_token(_user(_auth("jwt-value")))

    assert token.access_token == "jwt-value"
    assert authnz.calls == 1


def test_refresh_raising_becomes_a_typed_token_error():
    authnz = FakeAuthnz(RuntimeError("provider down"))

    with pytest.raises(TapisTokenError) as exc:
        _source(authnz).get_user_token(_user(_auth()))

    assert exc.value.code == TapisTokenError.REFRESH_FAILED


def test_user_without_a_linked_identity_is_a_distinct_failure():
    authnz = FakeAuthnz({"refreshed": False, "reauthentication_required": False})

    with pytest.raises(TapisTokenError) as exc:
        _source(authnz).get_user_token(_user(None))

    assert exc.value.code == TapisTokenError.NO_LINKED_IDENTITY


def test_linked_identity_without_a_stored_token_is_a_distinct_failure():
    authnz = FakeAuthnz({"refreshed": False, "reauthentication_required": False})
    auth = _auth()
    auth.extra_data = {}

    with pytest.raises(TapisTokenError) as exc:
        _source(authnz).get_user_token(_user(auth))

    assert exc.value.code == TapisTokenError.NO_TOKEN
