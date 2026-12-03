"""Destination-param helpers shared by the Tapis job request builders.

Both the native Tapis runner and the Pulsar-over-Tapis client submit through the
same generic app, so they agree on its appArg name and on how destination params
become Tapis request fields.
"""

import re
from typing import Any

# Must match the appArgs entry name in app/app-definition.json. Tapis matches a
# request appArg to the app definition BY NAME; a mismatch means the app's own
# REQUIRED arg (carrying its placeholder value) is appended instead and the
# launcher execs the wrong path.
WRAPPER_APP_ARG_NAME = "wrapperPath"


def normalize_scheduler_options(value: Any) -> list[Any] | None:
    """Accept a list of directives or a comma/newline separated string.

    Each becomes a Tapis ``schedulerOptions`` entry ``{name, arg}`` whose ``arg``
    is the raw scheduler directive (e.g. ``--partition=normal``).
    """
    if not value:
        return None
    if isinstance(value, str):
        items = [v.strip() for v in re.split(r"[\n,]", value) if v.strip()]
    else:
        items = [str(v).strip() for v in value if str(v).strip()]
    if not items:
        return None
    return [{"name": f"opt{i}", "arg": item} for i, item in enumerate(items)]


def int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
