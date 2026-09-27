"""The bounded supported-execution surface gate.

The Tapis job manifest is only *authoritative* inside an explicitly bounded set
of tool/job features (see the design doc, "The manifest is only authoritative
inside a bounded surface", and manifest.py's module docstring). Galaxy can inject
local paths into the command line without ever calling a ComputeEnvironment
rewrite, and can generate artifacts the manifest never records. Rather than let
those corrupt a staged run silently, this gate rejects them at queue time with an
actionable message so each is a deliberate future work item.

HONEST LIMITATION: static detection here is *partial*. A substring scan of a
tool's command template cannot see config-file templates, macro expansions,
tool-data-table lookups, or arbitrary local paths reached at runtime through the
``__app__`` object. The intended full guarantee is the combination of (a) the
bounded tool-type allow-list below and (b) a Phase-1 generated-artifact inventory
(a filesystem before/after diff across ``job_wrapper.prepare()`` asserting every
new file is a registered manifest ``StagedFile``).

STATUS: the generated-artifact inventory (b) is NOT yet implemented -- it is a
tracked Phase-1 item. Until it exists, this
gate plus the command-path property test in tests are the only drift guards, and
they are partial. Do not read this gate as a completeness guarantee.

Pure logic, no Galaxy import -- unit-testable with lightweight fake tool/job
objects.
"""

from __future__ import annotations

from dataclasses import (
    dataclass,
    field,
)
from typing import (
    Any,
)


@dataclass(frozen=True)
class SurfaceDecision:
    """Whether a job is inside the supported surface, and why not if not."""

    supported: bool
    reasons: list[str] = field(default_factory=list)


# The MVP surface is a single tool type: ordinary command-line tools. Every other
# tool type either needs Galaxy's Python environment on the compute node, a live
# tunnel, or local-only semantics the staged model can't honor. Expanding the
# surface (design doc Phase 4) means validating a type and adding it here -- an
# allow-list keeps that a deliberate act rather than an accidental omission.
SUPPORTED_TOOL_TYPES = frozenset({"default"})

# Tool ids that fetch/upload data and expect Galaxy's local environment. These
# are also flagged by ``requires_galaxy_python_environment`` (they live in
# GALAXY_LIB_TOOLS_UNVERSIONED, tools/__init__.py:290), but an explicit id check
# yields a clearer message and works on fakes that don't implement the property.
UNSUPPORTED_TOOL_IDS = frozenset(
    {
        "upload1",
        "__DATA_FETCH__",
        "send_to_cloud",
        "directory_uri",
        "export_remote",
    }
)

# Specific messages for tool types we recognize as unsupported; anything else not
# in SUPPORTED_TOOL_TYPES gets the generic message.
_TOOL_TYPE_REASONS = {
    # No "cwl" ToolClass is even registered in current Galaxy -- create_tool_from_source
    # raises ToolLoadError before the object exists (tools/__init__.py:461) -- so this
    # branch is defense-in-depth for older/variant builds. CWL also generates
    # cwl_params.json + a relocate helper the manifest never models (command_factory.py:131).
    "cwl": "CWL tools are not supported: CWL staging/relocation is outside the manifest model",
    "interactive": (
        "interactive tools need a live entry-point tunnel to a long-running "
        "container, which a staged Tapis batch job cannot provide"
    ),
    "data_source": (
        "data_source tools fetch external data and expect Galaxy's local "
        "environment / galaxy.json semantics, not a staged compute node"
    ),
    "data_source_async": (
        "async data_source tools fetch external data and expect Galaxy's local "
        "environment, not a staged compute node"
    ),
    "data_destination": "data_destination tools push data out from Galaxy's local environment",
    "manage_data": "data-manager tools write to Galaxy's local tool-data tables",
}

# Substrings whose presence in a tool's command template means a LOCAL path (or a
# local-only write) reaches the command line without a ComputeEnvironment rewrite.
# NOTE ``__tool_directory__`` and ``__new_file_path__`` are intentionally absent:
# those DO route through the ComputeEnvironment (tools/evaluation.py:639,647) and
# are therefore honored by the manifest.
_FORBIDDEN_COMMAND_TOKENS = {
    "__local_working_directory__": "injects Galaxy's LOCAL working directory without a rewrite (tools/evaluation.py:641)",
    "__app__": "exposes the whole app object, so any local app.config path can reach the command line unrewritten (tools/evaluation.py:643)",
    "GALAXY_DATA_INDEX_DIR": "embeds the local tool-data path (tools/evaluation.py:650)",
    "__tool_data_path__": "embeds the local tool-data path (tools/evaluation.py:650)",
    "GALAXY_ROOT_DIR": "embeds the local Galaxy root directory (tools/evaluation.py:653)",
    "__root_dir__": "embeds the local Galaxy root directory (tools/evaluation.py:653)",
    "paths_as_file": "writes a temp file into the (remote) job working directory during local preparation (tools/wrappers.py:542)",
}


def _get_tool(job_wrapper: Any) -> Any | None:
    return getattr(job_wrapper, "tool", None)


def _command_text(tool: Any) -> str:
    """The tool's command template text, for a best-effort local-path scan.

    Only string command/shell_command attributes are scanned -- config-file
    templates and macro expansions are out of reach here (see module docstring).
    """
    parts: list[str] = []
    for attr in ("command", "shell_command"):
        val = getattr(tool, attr, None)
        if isinstance(val, str):
            parts.append(val)
    return "\n".join(parts)


def check_supported(job_wrapper: Any) -> SurfaceDecision:
    """Decide whether ``job_wrapper``'s tool is inside the supported surface.

    Accumulates every failing reason (they compose -- a tool can trip several)
    so the queue-time failure message is specific and complete.
    """
    reasons: list[str] = []

    tool = _get_tool(job_wrapper)
    if tool is None:
        return SurfaceDecision(False, ["job has no resolvable tool to vet against the supported surface"])

    tool_type = getattr(tool, "tool_type", "default") or "default"
    if tool_type not in SUPPORTED_TOOL_TYPES:
        reasons.append(
            _TOOL_TYPE_REASONS.get(
                tool_type,
                f"tool_type {tool_type!r} is outside the supported surface (only 'default' command tools are supported)",
            )
        )

    # Legacy <command interpreter="..."> builds an executable path from the LOCAL
    # tool.tool_dir, bypassing compute_environment.tool_directory() (evaluation.py:781).
    if getattr(tool, "interpreter", None):
        reasons.append(
            "legacy <command interpreter=...> resolves the executable against the local tool "
            "directory, bypassing the ComputeEnvironment (tools/evaluation.py:781)"
        )

    # Tools that need Galaxy's Python on the compute node -- LS6 has no Galaxy venv.
    # The property can touch tool.app.config; treat an evaluation failure as a
    # conservative reject rather than crash the whole queue attempt.
    try:
        requires_galaxy_python = bool(getattr(tool, "requires_galaxy_python_environment", False))
    except Exception:
        reasons.append(
            "could not evaluate requires_galaxy_python_environment; rejecting conservatively "
            "(the staged compute node has no Galaxy Python environment)"
        )
    else:
        if requires_galaxy_python:
            reasons.append("tool requires Galaxy's Python environment, which is not present on the staged compute node")

    tool_ids = {i for i in (getattr(tool, "id", None), getattr(tool, "old_id", None)) if i}
    if tool_ids & UNSUPPORTED_TOOL_IDS:
        reasons.append(
            "upload/data-fetch tools (e.g. upload1, __DATA_FETCH__) run in the local Galaxy environment and are not staged"
        )

    command_text = _command_text(tool)
    for token, why in _FORBIDDEN_COMMAND_TOKENS.items():
        if token in command_text:
            reasons.append(f"command template references {token}, which {why}")

    return SurfaceDecision(supported=not reasons, reasons=reasons)
