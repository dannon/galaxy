"""Unit tests for galaxy.jobs.runners.util.tapis.tokens -- no Galaxy, no network.

OIDCTokenSource talks to Galaxy's AuthnzManager by duck-typing, so the contract
is only enforced here. The refresh-result key name in particular is easy to get
wrong and fails silently: an unrecognized key just means the re-auth signal is
never seen and a stale token is handed to a live submit.
"""

from __future__ import annotations

import base64
import json
import time
import types

import pytest

from galaxy.jobs.runners.util.tapis.tokens import (
    load_token_map,
    OIDCTokenSource,
    StaticMapTokenSource,
    TapisTokenError,
)

PROVIDER = "tapis"
TENANT = "cwic"


def _jwt(username="alice", tenant=TENANT, expires_in=3600, **extra):
    """An unsigned JWT with Tapis-shaped claims (signature checking is Tapis's job)."""
    claims = {"tapis/username": username, "tapis/tenant_id": tenant, **extra}
    if expires_in is not None:
        claims["exp"] = int(time.time()) + expires_in

    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(claims)}.sig"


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


def _auth(access_token: str | None = None, uid: str = f"{TENANT}:alice"):
    return types.SimpleNamespace(
        provider=PROVIDER,
        uid=uid,
        extra_data={"access_token": access_token or _jwt()},
    )


def _user(auth=None):
    return types.SimpleNamespace(social_auth=[auth] if auth is not None else [])


def _source(authnz):
    return OIDCTokenSource(trans=object(), authnz_manager=authnz, provider=PROVIDER, tenant=TENANT)


def test_reauthentication_required_is_surfaced_as_a_token_error():
    # The key is "reauthentication_required" (galaxy.authnz.managers.RefreshResult).
    # Reading any other key silently returns a stale token instead of failing.
    authnz = FakeAuthnz({"refreshed": False, "reauthentication_required": True})

    with pytest.raises(TapisTokenError) as exc:
        _source(authnz).get_user_token(_user(_auth()))

    assert exc.value.code == TapisTokenError.REFRESH_FAILED


def test_healthy_refresh_returns_the_stored_access_token():
    authnz = FakeAuthnz({"refreshed": True, "reauthentication_required": False})
    access_token = _jwt()

    token = _source(authnz).get_user_token(_user(_auth(access_token)))

    assert token.access_token == access_token
    assert token.tapis_username == "alice"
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


# -- identity comes from the verified login mapping ----------------------------
#
# The username is also who the service identity grants dataset READ to, so a
# wrong name is a cross-user data exposure, not just a bad path. Galaxy's Tapis
# login backend stores a verified "<tenant>:<username>" uid (from a server-side
# /v3/oauth2/userinfo call); the unverified token claim may only confirm it.

HEALTHY = {"refreshed": False, "reauthentication_required": False}


def _code(auth):
    with pytest.raises(TapisTokenError) as exc:
        _source(FakeAuthnz(HEALTHY)).get_user_token(_user(auth))
    return exc.value.code


def test_username_comes_from_the_verified_login_uid():
    token = _source(FakeAuthnz(HEALTHY)).get_user_token(_user(_auth(_jwt("alice"), uid=f"{TENANT}:alice")))
    assert token.tapis_username == "alice"


def test_token_naming_a_different_user_than_the_login_is_refused():
    assert _code(_auth(_jwt("mallory"), uid=f"{TENANT}:alice")) == TapisTokenError.IDENTITY_MISMATCH


def test_login_from_another_tenant_is_refused():
    assert _code(_auth(_jwt("alice", tenant="other"), uid="other:alice")) == TapisTokenError.IDENTITY_MISMATCH


def test_token_from_another_tenant_is_refused():
    assert _code(_auth(_jwt("alice", tenant="other"), uid=f"{TENANT}:alice")) == TapisTokenError.IDENTITY_MISMATCH


def test_uid_without_a_tenant_prefix_is_refused():
    assert _code(_auth(_jwt("alice"), uid="alice")) == TapisTokenError.IDENTITY_MISMATCH


def test_token_without_a_username_claim_is_refused():
    # No falling back to `sub`: truncating "alice@elsewhere" to "alice" is the
    # mapping mistake that lets one identity stand in for another.
    token = _jwt(username=None, sub="alice@elsewhere")
    assert _code(_auth(token, uid=f"{TENANT}:alice")) == TapisTokenError.IDENTITY_MISMATCH


# -- a failed refresh must not hand back a stale token -------------------------


def test_expired_token_after_a_quiet_refresh_failure_is_refused():
    # AuthnzManager reports most refresh errors as reauthentication_required=False
    # (galaxy.authnz.managers), so the stored token's own expiry is the only guard.
    assert _code(_auth(_jwt(expires_in=-60))) == TapisTokenError.REFRESH_FAILED


def test_token_with_no_expiry_is_refused():
    assert _code(_auth(_jwt(expires_in=None))) == TapisTokenError.REFRESH_FAILED


# -- the static (development) map binds names to tokens too ---------------------


def test_static_map_refuses_a_token_for_a_different_user():
    source = StaticMapTokenSource({"a@example.org": {"tapis_username": "alice", "access_token": _jwt("mallory")}})
    with pytest.raises(TapisTokenError) as exc:
        source.get_user_token({"email": "a@example.org"})
    assert exc.value.code == TapisTokenError.IDENTITY_MISMATCH


def test_static_map_returns_the_bound_identity():
    source = StaticMapTokenSource({"a@example.org": {"tapis_username": "alice", "access_token": _jwt("alice")}})
    assert source.get_user_token({"email": "a@example.org"}).tapis_username == "alice"


def test_load_token_map_strips_surrounding_whitespace_from_tokens(tmp_path):
    # A token pasted into a file usually brings its trailing newline along.
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"alice@example.org": {"access_token": " abc.def.ghi\n", "tapis_username": "alice"}}))
    assert load_token_map(str(path))["alice@example.org"]["access_token"] == "abc.def.ghi"
