"""Checks on the Tapis systems a job runs on, shared by the Tapis runners."""

from typing import (
    Any,
    Protocol,
)

API_USER_ID = "${apiUserId}"
# What the user sees; the system's details go to the log, for the administrator.
PER_USER_SYSTEM_FAILURE = (
    "This Galaxy's Tapis destination is misconfigured and cannot run jobs under your "
    "TACC account. Please contact the Galaxy administrator."
)


class PerUserSystemError(RuntimeError):
    """A system the job would use does not run as the submitting user.

    Per-user separation rests on the execution and staging systems resolving
    ``effectiveUserId`` to the caller. A static value runs every user's job as
    one host account, so the runner refuses to submit rather than assume.
    """


class SystemReader(Protocol):
    def get_system(self, system_id: str, *, token: str) -> dict[str, Any]: ...


def require_per_user_system(client: SystemReader, system_id: str, token: str) -> None:
    """Raise :class:`PerUserSystemError` unless ``system_id`` runs jobs as the caller."""
    try:
        system = client.get_system(system_id, token=token)
    except Exception as exc:
        raise PerUserSystemError(
            f"could not confirm Tapis system {system_id!r} runs jobs as the submitting user: {exc}"
        ) from exc
    effective_user = system.get("effectiveUserId")
    # Tapis resolves ${apiUserId} to the caller even with
    # resolveEffectiveUser=false, so the flag is the reliable signal; a
    # select= read returns it as a string. The raw value is the fallback
    # for a server that doesn't send the flag.
    dynamic = system.get("isDynamicEffectiveUser")
    if dynamic is None:
        per_user = effective_user == API_USER_ID
    else:
        per_user = dynamic is True or dynamic == "true"
    if not per_user:
        raise PerUserSystemError(
            f"Tapis system {system_id!r} is not per-user (effectiveUserId {effective_user!r}, "
            f"isDynamicEffectiveUser {dynamic!r}); jobs would not run as the submitting user"
        )
