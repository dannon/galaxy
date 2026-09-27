"""Offline validation of a rendered Tapis job request against the real spec.

The cheapest possible bug-catcher: we already render the full ``/v3/jobs/submit``
body during ``dry_run``, so we can check it against Tapis' own published schema
without a tenant, an account, or a network call. This catches the entire class of
"it 400s on first contact" mistakes -- misspelled field names, wrong types,
missing required fields -- at unit-test speed.

The schema in ``tapis_submit_job.schema.json`` is the transitive closure
of ``ReqSubmitJob`` vendored from the Tapis Jobs OpenAPI spec
(``tapis-project/openapi-jobs``). Regenerate it with
``scripts/refresh_tapis_schema.py`` when Tapis publishes a new version.

STRICT MODE (default): the published schema does *not* declare
``additionalProperties: false``, so on its own it would happily accept a typo'd
``execSystemInputDirr``. Since a field Tapis does not recognize is silently
ignored -- the worst failure mode, because the job runs with the wrong layout --
strict mode layers ``additionalProperties: false`` onto the objects we construct
and reports unknown keys as errors. Turn it off to validate against the letter of
the spec only.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import (
    Any,
    cast,
)

import jsonschema

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "tapis_submit_job.schema.json")

# Objects we build ourselves and therefore know the full key set of. Anything
# else in these is a typo or a stale field name.
_STRICT_DEFS = (
    "ReqSubmitJob",
    "JobFileInput",
    "JobFileInputArray",
    "JobParameterSet",
    "JobArgSpec",
    "KeyValuePair",
    "IncludeExcludeFilter",
    "LogConfig",
    "ReqSubscribe",
)


@lru_cache(maxsize=2)
def load_schema(strict: bool = True) -> dict[str, Any]:
    with open(SCHEMA_PATH) as fh:
        schema: dict[str, Any] = json.load(fh)
    if not strict:
        return schema
    schema = cast(dict[str, Any], json.loads(json.dumps(schema)))  # deep copy; lru_cache hands out refs
    defs = schema.get("$defs", {})
    for name in _STRICT_DEFS:
        target = schema if name == "ReqSubmitJob" else defs.get(name)
        if isinstance(target, dict) and "properties" in target:
            target["additionalProperties"] = False
    return schema


def validate_submit_request(request: Any, *, strict: bool = True) -> list[str]:
    """Return a list of human-readable schema errors; empty means valid."""
    validator = jsonschema.Draft202012Validator(load_schema(strict))
    errors = []
    for err in sorted(validator.iter_errors(request), key=lambda e: list(e.absolute_path)):
        where = "/".join(str(p) for p in err.absolute_path) or "<root>"
        errors.append(f"{where}: {err.message}")
    return errors


def assert_valid(request: Any, *, strict: bool = True, context: str | None = None) -> None:
    """Raise ValueError with every schema problem, or return quietly."""
    problems = validate_submit_request(request, strict=strict)
    if problems:
        prefix = f"{context}: " if context else ""
        raise ValueError(
            f"{prefix}rendered Tapis submit request does not match the Tapis v3 schema:\n  " + "\n  ".join(problems)
        )


def schema_version() -> str:
    """The Tapis spec version this vendored schema came from (for provenance)."""
    description = str(load_schema(False).get("description", ""))
    marker = "JobsAPI.yaml, version "
    if marker in description:
        return description.split(marker, 1)[1].split(")", 1)[0]
    return "unknown"
