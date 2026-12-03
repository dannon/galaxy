"""Pluggable per-user Tapis token source -- the seam to the RAS workstream.

The runner needs exactly two things per Galaxy user, and nothing about how the
user authenticated:

1. a valid Tapis access token for the CWIC tenant (refreshed transparently), and
2. the Tapis username that token belongs to, which Tapis resolves to a host login
   with registered credentials on the staging and execution systems.

The username is also who the service identity grants dataset access to, so it
must come from a verified source -- the ``<tenant>:<username>`` uid Galaxy's Tapis
login backend records from a server-side ``/v3/oauth2/userinfo`` call -- with the
token's own (unverified) claim required to agree. Any disagreement fails closed.

Everything upstream -- RAS federation, TACC account linking/provisioning, token
lifecycle -- lives behind :class:`TapisTokenSource` and is invisible here. That
is what lets the runner be built and tested in parallel with the RAS work.

Design guardrail enforced by the *type system*: submission requires a
:class:`UserTapisToken`; monitoring/reconciliation/grant-admin use a
:class:`ServiceTapisToken`. They are distinct types, so accidentally submitting a
job with the service identity -- which would resolve ``${apiUserId}`` to the
service account and destroy per-user separation -- is a type error, not a subtle
runtime bug.

This module avoids importing Galaxy at module load; the OIDC source imports
Galaxy helpers lazily so the file is importable (and the static/dev source
testable) without a Galaxy environment.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from dataclasses import dataclass
from datetime import (
    datetime,
    timedelta,
    UTC,
)
from typing import (
    Any,
    cast,
    Protocol,
    runtime_checkable,
)

# Refresh/renew a token if it expires within this window.
DEFAULT_EXPIRY_SKEW = timedelta(minutes=5)


class TapisTokenError(Exception):
    """A typed, user-actionable token failure.

    ``code`` is one of NO_LINKED_IDENTITY / REFRESH_FAILED / NO_CREDENTIAL /
    NO_TOKEN / IDENTITY_MISMATCH. The runner turns this into a queue-time
    ``job_wrapper.fail()`` with an actionable message ("link your TACC account"),
    never a stack trace.
    """

    NO_LINKED_IDENTITY = "NO_LINKED_IDENTITY"
    REFRESH_FAILED = "REFRESH_FAILED"
    NO_CREDENTIAL = "NO_CREDENTIAL"
    NO_TOKEN = "NO_TOKEN"
    IDENTITY_MISMATCH = "IDENTITY_MISMATCH"
    # The Pulsar runner could not find the user's scratch root to stage under.
    SCRATCH_UNRESOLVED = "scratch_unresolved"

    def __init__(self, code: str, message: str, *, system_id: str | None = None):
        self.code = code
        self.system_id = system_id
        super().__init__(f"[{code}] {message}" + (f" (system={system_id})" if system_id else ""))


def token_error_message(exc: TapisTokenError) -> str:
    """Turn a typed :class:`TapisTokenError` into an actionable user message."""
    messages = {
        TapisTokenError.NO_LINKED_IDENTITY: (
            "Your Galaxy account is not linked to a TACC/Tapis identity. Link your "
            "TACC account to run jobs on this resource."
        ),
        TapisTokenError.REFRESH_FAILED: (
            "Your TACC/Tapis session has expired and could not be refreshed. Please "
            "log in again to re-link your TACC account."
        ),
        TapisTokenError.NO_CREDENTIAL: (
            "No Tapis credential is registered for you on the required system. Contact "
            "support to register your TACC credentials."
        ),
        TapisTokenError.NO_TOKEN: (
            "No Tapis access token is available for your account. Re-link your TACC account and try again."
        ),
        TapisTokenError.IDENTITY_MISMATCH: (
            "Your stored TACC/Tapis session does not match the TACC account linked to your Galaxy account. "
            "Please log out and log in again with your TACC account."
        ),
        TapisTokenError.SCRATCH_UNRESOLVED: (
            "Galaxy could not find your scratch directory on the execution system. Please contact the "
            "Galaxy administrator."
        ),
    }
    base = messages.get(exc.code, "Could not obtain a Tapis access token for your account.")
    system_id = exc.system_id
    if system_id:
        base = f"{base} (system: {system_id})"
    return base


@dataclass(frozen=True)
class UserTapisToken:
    """A Tapis access token that resolves to a specific end user."""

    access_token: str
    tapis_username: str  # the tapis/username claim -> host login (via loginUser or identity)
    expires_at: datetime | None = None

    def is_expiring(self, skew: timedelta = DEFAULT_EXPIRY_SKEW, *, now: datetime | None = None) -> bool:
        return _is_expiring(self.expires_at, skew, now=now)


@dataclass(frozen=True)
class ServiceTapisToken:
    """A Tapis access token for the runner's own service identity.

    Deliberately NOT interchangeable with :class:`UserTapisToken`: used only for
    status polling, reconciliation and (as the static-store owner) granting and
    revoking per-path dataset permissions. Never for job submission.
    """

    access_token: str
    expires_at: datetime | None = None

    def is_expiring(self, skew: timedelta = DEFAULT_EXPIRY_SKEW, *, now: datetime | None = None) -> bool:
        return _is_expiring(self.expires_at, skew, now=now)


def _is_expiring(expires_at: datetime | None, skew: timedelta, *, now: datetime | None = None) -> bool:
    if expires_at is None:
        return False  # unknown expiry -> assume caller manages refresh elsewhere
    now = now or datetime.now(UTC)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return now + skew >= expires_at


@runtime_checkable
class TapisTokenSource(Protocol):
    """Resolve the owning user's Tapis token for a job."""

    def get_user_token(self, user: Any) -> UserTapisToken:
        """Return a valid :class:`UserTapisToken` for the given Galaxy user.

        Raises :class:`TapisTokenError` (NO_LINKED_IDENTITY / NO_TOKEN /
        REFRESH_FAILED) if a usable token cannot be produced.
        """
        ...


def decode_jwt_claims(token: str) -> dict[str, Any]:
    """Best-effort, UNVERIFIED decode of a JWT payload.

    Used only to cross-check a token against an identity established elsewhere
    and to read its expiry. Never the source of an identity -- signature
    verification is Tapis's job.
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("not a JWT")
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"undecodable JWT payload: {exc}") from exc
    return cast(dict[str, Any], json.loads(raw))


def confirm_token_identity(token: str, *, username: str, tenant: str | None) -> None:
    """Require the token's ``tapis/username`` (and tenant, if present) to match.

    The expected identity comes from somewhere verified; this only catches a
    stored token that belongs to someone else. There is deliberately no fallback
    to ``sub`` -- truncating ``alice@elsewhere`` to ``alice`` is how one identity
    ends up standing in for another.
    """
    try:
        claims = decode_jwt_claims(token)
    except (ValueError, json.JSONDecodeError):
        claims = {}
    claimed = claims.get("tapis/username")
    if claimed != username:
        raise TapisTokenError(
            TapisTokenError.IDENTITY_MISMATCH,
            f"access token names {claimed!r}, expected {username!r}",
        )
    claimed_tenant = claims.get("tapis/tenant_id")
    if tenant and claimed_tenant is not None and claimed_tenant != tenant:
        raise TapisTokenError(
            TapisTokenError.IDENTITY_MISMATCH,
            f"access token is for tenant {claimed_tenant!r}, expected {tenant!r}",
        )


def _expiry_from_claims(token: str) -> datetime | None:
    try:
        exp = decode_jwt_claims(token).get("exp")
    except (ValueError, json.JSONDecodeError):
        return None
    if exp is None:
        return None
    try:
        return datetime.fromtimestamp(float(exp), tz=UTC)
    except (TypeError, ValueError, OverflowError):
        return None


class StaticMapTokenSource:
    """Dev/test token source: a static map of Galaxy user -> Tapis identity.

    Exercises the full per-user code path from the first line of runner code
    without a RAS deployment. Refuses a mapping that points two Galaxy users at
    the same Tapis username, so the "just use one service token for everyone"
    shortcut is impossible even in dev.

    ``mapping`` maps a Galaxy user key (email or id -- see ``user_key``) to a
    dict ``{"access_token": ..., "tapis_username": ..., "expires_at": ...?}``.
    """

    def __init__(self, mapping: dict[str, dict[str, Any]], *, user_key: str = "email"):
        seen: dict[str, str] = {}
        for gkey, entry in mapping.items():
            tuser = entry.get("tapis_username")
            if not tuser:
                raise ValueError(f"StaticMapTokenSource: entry for {gkey!r} needs an explicit tapis_username")
            if tuser in seen:
                raise ValueError(
                    f"StaticMapTokenSource: tapis username {tuser!r} mapped to both "
                    f"{seen[tuser]!r} and {gkey!r} -- per-user separation requires a 1:1 mapping"
                )
            seen[tuser] = gkey
        self._mapping = mapping
        self._user_key = user_key

    def _key_for(self, user: Any) -> str:
        value = getattr(user, self._user_key, None)
        if value is None and isinstance(user, dict):
            value = user.get(self._user_key)
        if value is None:
            value = str(user)
        return str(value)

    def get_user_token(self, user: Any) -> UserTapisToken:
        key = self._key_for(user)
        entry = self._mapping.get(key)
        if not entry:
            raise TapisTokenError(TapisTokenError.NO_LINKED_IDENTITY, f"no Tapis identity mapped for {key!r}")
        access_token = entry["access_token"]
        tapis_username = entry["tapis_username"]
        confirm_token_identity(access_token, username=tapis_username, tenant=None)
        expires_at = entry.get("expires_at") or _expiry_from_claims(access_token)
        return UserTapisToken(access_token=access_token, tapis_username=tapis_username, expires_at=expires_at)


class OIDCTokenSource:
    """Production token source backed by Galaxy's stored OIDC tokens.

    Reads the configured provider's ``UserAuthnzToken`` from ``user.social_auth``
    (``extra_data.access_token`` / ``refresh_token``) and refreshes near expiry
    via ``AuthnzManager.refresh_expiring_oidc_tokens_for_provider`` -- the same
    machinery Galaxy PR #22484 uses for DRS. Galaxy is imported lazily so this
    module stays importable/testable without a Galaxy environment.

    ``provider`` is the OIDC provider name for Tapis (e.g. ``"tapis"``) and
    ``tenant`` the Tapis tenant the runner submits to. Construct with the request
    transaction and the app's AuthnzManager; both are available to a runner via
    ``self.app``.

    The username comes from the login-time uid (``galaxy.authnz.tapis`` stores
    ``"<tenant>:<username>"`` from Tapis's userinfo endpoint), not from the token.
    """

    def __init__(self, trans: Any, authnz_manager: Any, *, provider: str, tenant: str):
        self._trans = trans
        self._authnz = authnz_manager
        self._provider = provider
        self._tenant = tenant

    def _username_from_login(self, auth: Any) -> str:
        uid = getattr(auth, "uid", None) or ""
        uid_tenant, sep, username = uid.partition(":")
        if not sep or not username or uid_tenant != self._tenant:
            raise TapisTokenError(
                TapisTokenError.IDENTITY_MISMATCH,
                f"linked {self._provider!r} identity {uid!r} is not a {self._tenant!r} account",
            )
        return username

    def _auth_for(self, user: Any) -> Any:
        for authnz_token in getattr(user, "social_auth", []) or []:
            if authnz_token.provider == self._provider:
                return authnz_token
        return None

    def get_user_token(self, user: Any) -> UserTapisToken:
        if user is None:
            raise TapisTokenError(TapisTokenError.NO_LINKED_IDENTITY, "no user on the job")
        auth = self._auth_for(user)
        if auth is None:
            raise TapisTokenError(
                TapisTokenError.NO_LINKED_IDENTITY,
                f"user has no linked {self._provider!r} identity",
            )
        # Refresh if expiring; refresh_expiring_oidc_tokens_for_provider is a
        # no-op when the token is still valid.
        try:
            result = self._authnz.refresh_expiring_oidc_tokens_for_provider(self._trans, auth)
        except Exception as exc:  # noqa: BLE001 -- surface as a typed token error
            raise TapisTokenError(TapisTokenError.REFRESH_FAILED, f"token refresh raised: {exc}") from exc
        # Key is "reauthentication_required" -- see galaxy.authnz.managers.RefreshResult.
        # It is a TypedDict, so this is a plain dict at runtime.
        if isinstance(result, dict) and result.get("reauthentication_required"):
            raise TapisTokenError(
                TapisTokenError.REFRESH_FAILED,
                f"{self._provider!r} token expired and requires re-authentication",
            )
        extra = getattr(auth, "extra_data", None) or {}
        access_token = extra.get("access_token")
        if not access_token:
            raise TapisTokenError(TapisTokenError.NO_TOKEN, f"no access token stored for {self._provider!r}")
        tapis_username = self._username_from_login(auth)
        confirm_token_identity(access_token, username=tapis_username, tenant=self._tenant)
        # Most refresh failures come back as reauthentication_required=False, so the
        # stored token's own expiry is the only thing standing between a failed
        # refresh and handing a stale token to grants and submission.
        expires_at = _expiry_from_claims(access_token)
        if expires_at is None or _is_expiring(expires_at, timedelta(0)):
            raise TapisTokenError(
                TapisTokenError.REFRESH_FAILED,
                f"{self._provider!r} token is expired or has no expiry and could not be refreshed",
            )
        return UserTapisToken(access_token=access_token, tapis_username=tapis_username, expires_at=expires_at)


def load_token_map(value: str | None) -> dict[str, Any]:
    """A :class:`StaticMapTokenSource` mapping from a JSON file path or inline JSON."""
    if not value:
        return {}
    if os.path.exists(value):
        with open(value) as fh:
            mapping = cast(dict[str, Any], json.load(fh))
    else:
        mapping = cast(dict[str, Any], json.loads(value))
    for key, entry in mapping.items():
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("access_token"), str):
            entry["access_token"] = entry["access_token"].strip()
        if entry.get("expires_at") is not None:
            entry["expires_at"] = _parse_expires_at(key, entry["expires_at"])
    return mapping


def _parse_expires_at(key: str, value: Any) -> datetime:
    """JSON can only give an expiry as ISO 8601 text or epoch seconds; token code compares datetimes."""
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, tz=UTC)
    except (ValueError, OverflowError, OSError):
        pass
    raise ValueError(f"token_map entry for {key!r} has an unreadable expires_at")


def require_header_safe_token(token: str) -> None:
    """Refuse a token that can't be sent as an HTTP header value; the error never quotes it."""
    if not token or any(char.isspace() or not char.isprintable() for char in token):
        raise TapisTokenError(TapisTokenError.NO_TOKEN, "access token contains whitespace or control characters")


class RunnerTrans:
    """Minimal transaction-shaped object for the OIDC token source.

    TODO(oidc): validate the required surface against AuthnzManager on a live
    deployment; a runner thread has no real web transaction.
    """

    def __init__(self, *, app: Any, sa_session: Any, user: Any) -> None:
        self.app = app
        self.sa_session = sa_session
        self.user = user


class ServiceTokenSource:
    """Provides the runner's own service identity (client-credentials).

    Used for status polling, reconciliation, and -- as the static dataset-store
    system owner -- granting/revoking per-path dataset permissions. Returns a
    :class:`ServiceTapisToken`, which cannot be used where a
    :class:`UserTapisToken` is required.

    ``token_fetcher`` is a zero-arg callable returning
    ``(access_token, expires_at|None)``; in production it performs the Tapis
    client-credentials grant against the tenant (see client.py's auth helper),
    injected here so this class stays transport-agnostic and testable.
    """

    def __init__(self, token_fetcher: Any):
        self._fetch = token_fetcher
        self._cached: ServiceTapisToken | None = None

    def get_service_token(self) -> ServiceTapisToken:
        if self._cached is not None and not self._cached.is_expiring():
            return self._cached
        access_token, expires_at = self._fetch()
        self._cached = ServiceTapisToken(access_token=access_token, expires_at=expires_at)
        return self._cached
