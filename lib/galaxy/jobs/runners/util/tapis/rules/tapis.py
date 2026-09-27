"""Dynamic destination rules for routing jobs to the Tapis runner.

Point a dynamic destination at the ``galaxy.jobs.runners.util.tapis.rules``
package with ``rules_module`` (see the Tapis example in ``job_conf.sample.yml``). Two problems this solves that the runner
itself cannot:

1. **Routing, not failing.** Uploads (``__DATA_FETCH__``), collection-operation
   tools and anything needing Galaxy's Python environment must run *locally* --
   they are not staged. If the Tapis destination is the catch-all default, those
   jobs reach the runner and fail. ``__DATA_FETCH__`` in particular backs every
   upload, so getting this wrong breaks data import, not just an obscure tool.

2. **Telling the user early.** A user with no linked Tapis identity cannot run
   anything on Tapis. Discovering that inside the runner means the job is queued,
   dispatched and only then fails -- once per job. Checking here fails the
   *mapping* with an actionable message before the job is queued at all.

Nothing here talks to Tapis or the network, so it is safe to load in a handler.
"""

from typing import Any

from galaxy.jobs.mapper import JobMappingException
from galaxy.jobs.runners.util.tapis.surface import check_supported

# Tool ids that must always run locally regardless of anything else. These are
# Galaxy's own machinery, not user tools: they need Galaxy's Python environment
# and/or write directly into Galaxy-local storage.
ALWAYS_LOCAL_TOOL_IDS = frozenset(
    {
        "upload1",
        "__DATA_FETCH__",
        "send_to_cloud",
        "directory_uri",
        "export_remote",
    }
)

# Tool *types* that never make sense staged: expression tools are resolved inside
# Galaxy and produce no real command line.
ALWAYS_LOCAL_TOOL_TYPES = frozenset(
    {
        "expression",
        "data_source",
        "data_source_async",
        "manage_data",
        "interactive",  # GxIT needs a live tunnel; batch queues can't provide one
    }
)


def _is_always_local(tool: Any) -> bool:
    tool_ids = {i for i in (getattr(tool, "id", None), getattr(tool, "old_id", None)) if i}
    if tool_ids & ALWAYS_LOCAL_TOOL_IDS:
        return True
    if getattr(tool, "tool_type", None) in ALWAYS_LOCAL_TOOL_TYPES:
        return True
    # Tools that require Galaxy's Python environment cannot run on a compute node
    # with no Galaxy venv. The property can touch app config -- treat an error as
    # "route locally", the conservative direction.
    try:
        if getattr(tool, "requires_galaxy_python_environment", False):
            return True
    except Exception:
        return True
    return False


def tapis_or_local(
    job_wrapper: Any,
    tool: Any,
    user: Any,
    tapis_environment: str = "tapis",
    local_environment: str = "local",
    tapis_provider: str = "tapis",
    require_linked_identity: bool = True,
) -> str:
    """Route a job to the Tapis destination, or locally, or refuse with a reason.

    ``tapis_environment`` / ``local_environment`` / ``tapis_provider`` are read
    from the dynamic destination's params.
    """
    # 1. Galaxy's own machinery always runs locally. This is the routing that
    #    keeps uploads working.
    if _is_always_local(tool):
        return local_environment

    # 2. Anything the runner's supported-surface gate would reject also runs
    #    locally rather than failing. Same gate, used as a router -- so the gate
    #    stays the single definition of "what can be staged".
    if not check_supported(job_wrapper).supported:
        return local_environment

    # 3. Per-user separation is the point of this integration: a job can only go
    #    to Tapis if we can act as that user. Fail the *mapping* with something
    #    the user can act on, rather than queueing a job that will die later.
    if require_linked_identity:
        if user is None:
            raise JobMappingException(
                "This tool runs on TACC compute and requires a signed-in account. Please log in and try again."
            )
        linked = {a.provider for a in (getattr(user, "social_auth", None) or [])}
        if tapis_provider not in linked:
            raise JobMappingException(
                "Your Galaxy account is not linked to a TACC/Tapis identity, so jobs cannot "
                "run on TACC compute as you. Please link your TACC account in User > "
                "Preferences (or contact support) and re-run this job."
            )

    return tapis_environment
