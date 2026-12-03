"""TapisJobRunner -- a native, staged Galaxy job runner over the Tapis v3 Jobs API.

The runner follows Pulsar's staged-execution *sequencing* (it cannot reuse
``BaseJobRunner.prepare_job`` -- that calls ``job_wrapper.prepare()`` with no
arguments and so cannot inject a remote ComputeEnvironment; see
``runners/__init__.py:302`` and ``pulsar.py:514``) but records everything it
stages and expects into a single persisted :class:`TapisJobManifest` instead of
Pulsar's ad-hoc path-rewrite dicts. The manifest is the one source of truth for
the Tapis request, output reconstruction, and recovery/reconciliation.

The decision logic -- Tapis request rendering, the poll-tick action plan, the
remote layout, token-error messaging -- lives at the top as plain functions so it
can be unit-tested without driving a full ``queue_job``. Support modules live in
:mod:`galaxy.jobs.runners.util.tapis`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import (
    datetime,
    timedelta,
    UTC,
)
from enum import Enum
from typing import (
    Any,
    cast,
)

from galaxy import model
from galaxy.job_execution.output_collect import default_exit_code_file
from galaxy.jobs.command_factory import build_command
from galaxy.jobs.runners import (
    AsynchronousJobRunner,
    JobState,
)
from galaxy.jobs.runners.util.tapis import surface
from galaxy.jobs.runners.util.tapis.client import (
    TapisClient,
)
from galaxy.jobs.runners.util.tapis.compute_environment import (
    tapis_url,
    TapisComputeEnvironment,
)
from galaxy.jobs.runners.util.tapis.job_state import (
    TapisJobState,
)
from galaxy.jobs.runners.util.tapis.manifest import (
    ExpectedOutput,
    ExpectedOutputKind,
    MANIFEST_FILENAME,
    RemoteLayout,
    StagedFile,
    StagedFileRole,
    TapisJobManifest,
)
from galaxy.jobs.runners.util.tapis.outputs import (
    MissingExitCodeError,
    OutputReconstructor,
)
from galaxy.jobs.runners.util.tapis.staging import (
    Stager,
)
from galaxy.jobs.runners.util.tapis.states import (
    classify_status,
    MonitorAction,
    resubmit_kind,
    route_terminal,
    TapisCondition,
    TapisJobStatus,
    TerminalRoute,
)
from galaxy.jobs.runners.util.tapis.tokens import (
    _expiry_from_claims,
    OIDCTokenSource,
    ServiceTapisToken,
    ServiceTokenSource,
    StaticMapTokenSource,
    TapisTokenError,
    UserTapisToken,
)
from galaxy.jobs.runners.util.tapis.validate import (
    validate_submit_request,
)
from galaxy.util import asbool

log = logging.getLogger(__name__)

RUNNER_NAME = "TapisJobRunner"
REQUEST_FILENAME = "tapis_request.json"

# Must match the appArgs entry name in app/app-definition.json. Tapis matches a
# request appArg to the app definition BY NAME; a mismatch means the app's own
# REQUIRED arg (carrying its placeholder value) is appended instead and the
# launcher execs the wrong path.
WRAPPER_APP_ARG_NAME = "wrapperPath"

# Tapis job types. BATCH submits to the execution system's batch scheduler (Slurm
# on LS6) -- Tapis SSHes to the login node as the *end user* and submits there,
# which is what buys per-user separation on an HPC cluster. FORK runs the process
# directly on the target host with no scheduler, which is the right shape for a
# dedicated VM (the TDD's Workflow C ingestion VM is exactly this) and avoids
# batch queue latency for short tools.
#
# BATCH jobs inherit BOTH queues: Tapis' internal state machine AND the cluster's
# scheduler queue. That added latency -- not Slurm granularity, which CWIC
# already runs today -- is the real cost of the Tapis layer.
JOB_TYPE_BATCH = "BATCH"
JOB_TYPE_FORK = "FORK"
VALID_JOB_TYPES = (JOB_TYPE_BATCH, JOB_TYPE_FORK)

# Galaxy resubmission handlers key off JobState.runner_states members. Map the
# transport-neutral hints from states.resubmit_kind onto those member *names*
# (resolved to the real objects inside the runner, which imports Galaxy).
_RESUBMIT_RUNNER_STATE = {
    "walltime_reached": "WALLTIME_REACHED",
    "memory_limit_reached": "MEMORY_LIMIT_REACHED",
}


# ---------------------------------------------------------------------------
# Pure path helpers
# ---------------------------------------------------------------------------


def _posix_join(base: str, *parts: str) -> str:
    """Join remote (POSIX) path segments -- never os.path.join (host may be Windows)."""
    out = base.rstrip("/")
    for part in parts:
        seg = str(part).strip("/")
        if seg:
            out = f"{out}/{seg}"
    return out


def _read_static_token(value: str) -> tuple[str, datetime | None]:
    if os.path.exists(value):
        with open(value) as fh:
            value = fh.read().strip()
    return value, _expiry_from_claims(value)


def build_remote_layout(
    job_root_template: str,
    *,
    tapis_username: str,
    galaxy_job_id: int | str,
    attempt: int | str,
) -> RemoteLayout:
    """Resolve the deterministic remote job directory layout.

    Galaxy dictates the layout (Pulsar reads it back from a live agent; Tapis has
    no agent and its ``${JobUUID}`` macros only resolve *during* submission, after
    Galaxy has already embedded absolute paths in the command line). The remote
    job dir mirrors the local job working directory's internal structure, which
    is what makes both sealing and archive->local reconstruction a straight
    relpath mapping.

    NOTE: the template is resolved from the *tapis username*, but the on-disk
    scratch path is actually named for the resolved *host login*, which may
    differ when a system uses a ``loginUser`` mapping. MVP assumes identity;
    resolving ``effectiveUserId`` from the Systems service is a TODO.
    """
    root = job_root_template.format(
        tapis_username=tapis_username,
        galaxy_job_id=galaxy_job_id,
        job_id=galaxy_job_id,
        attempt=attempt,
    ).rstrip("/")
    if not root.startswith("/"):
        raise ValueError(
            f"remote_job_root_template must resolve to an absolute path on the execution system, got {root!r}"
        )
    # Two siblings under the per-job root: staged/ (staged IN -- inputs, configs,
    # env files, wrapper; also execSystemExecDir) and job/ (execSystemOutputDir,
    # the archived tree -- only what the job produces). See RemoteLayout's
    # docstring for why this split is load-bearing.
    staged_dir = _posix_join(root, "staged")
    job_dir = _posix_join(root, "job")
    return RemoteLayout(
        job_dir=job_dir,
        staged_dir=staged_dir,
        working_dir=_posix_join(job_dir, "working"),
        outputs_dir=_posix_join(job_dir, "outputs"),
        metadata_dir=_posix_join(job_dir, "metadata"),
        # Staged in, so kept OUT of the archived tree.
        configs_dir=_posix_join(staged_dir, "configs"),
        tools_dir=_posix_join(staged_dir, "tool_files"),
        tmp_dir=_posix_join(staged_dir, "tmp"),
        home_dir=None,
    )


def _job_name(galaxy_id_tag: int | str, attempt: int | str) -> str:
    raw = f"galaxy-{galaxy_id_tag}-{attempt}"
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw)[:64]


# ---------------------------------------------------------------------------
# Tapis request rendering (pure)
# ---------------------------------------------------------------------------


def _archive_relpath(remote_path: str, job_dir: str) -> str:
    job_dir = job_dir.rstrip("/") + "/"
    if remote_path.startswith(job_dir):
        return remote_path[len(job_dir) :]
    return remote_path.lstrip("/")


def archive_relpath(remote_path: str, job_dir: str) -> str:
    """Path of an archived artifact relative to the archive root (== job_dir)."""
    return _archive_relpath(remote_path, job_dir)


# NOTE: a previous `archive_excludes()` built exclude globs to keep staged inputs
# out of the archive. It was removed, for two reasons:
#   1. It did not work. Only FILE entries reach Tapis' filter, so bare-directory
#      entries matched nothing, and Java PathMatcher globs do not cross "/", so
#      "tool_files/*" missed every nested file.
#   2. It is unnecessary and expensive. The staged/ vs job/ split means the
#      archived subtree contains only produced files by construction, and an
#      EMPTY filter is what keeps Tapis' cheap single-element whole-subtree
#      archive transfer (any non-empty filter degrades it to one element per
#      file). Structure beats globs.


def remote_path_mapping(local_job_dir: str, layout: RemoteLayout) -> list[tuple[str, str]]:
    """Ordered (local prefix -> remote prefix) pairs, longest match first.

    The ComputeEnvironment rewrites paths *during* tool evaluation, but
    ``build_command`` adds more paths **afterwards**. ``tool_script.sh`` is
    handled by passing a remote ``script_directory``; what remains (notably the
    ``from_work_dir`` copy targets, which are Galaxy-local output paths) is
    rewritten here on the finished command line.

    Control files map into the staged/ tree, produced files into job/.
    """
    root = local_job_dir.rstrip(os.sep).rstrip("/")
    pairs = [
        # Produced by the job -> job/ (archived).
        (f"{root}/working", layout.working_dir),
        (f"{root}/outputs", layout.outputs_dir),
        (f"{root}/metadata", layout.metadata_dir),
        # Staged in -> staged/ (never archived).
        (f"{root}/configs", layout.configs_dir),
        (f"{root}/tool_files", layout.tools_dir),
    ]
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def rewrite_command_paths(command_line: str, local_job_dir: str, layout: RemoteLayout) -> str:
    """Rewrite Galaxy-local job-directory paths to their execution-system paths."""
    for local_prefix, remote_prefix in remote_path_mapping(local_job_dir, layout):
        command_line = command_line.replace(local_prefix, remote_prefix)
    return command_line


def find_unmapped_local_paths(text: str, local_job_dir: str) -> list[str]:
    """Any surviving reference to the local job directory.

    After rewriting, a leftover means something injected a path we do not know
    how to stage -- exactly the silent-wrong-answer case the design doc warns
    about. Callers fail the job rather than ship a command line pointing at a
    file that will not exist on the compute node. This is also the practical form
    of the "no local paths in the command line" drift guard.
    """
    root = local_job_dir.rstrip(os.sep).rstrip("/")
    if not root:
        return []
    return sorted(set(re.findall(re.escape(root) + r"[^\s'\"<>|;)&]*", text)))


def remote_tmp_dir_creation_statement(configured: Any, remote_tmp_dir: str) -> str:
    """``JobWrapper.tmp_dir_creation_statement`` for the execution system.

    Galaxy's own statement creates ``<local job dir>/tmp``, which doesn't exist
    remotely. An explicit expression (e.g. ``$TMPDIR``) already names a location
    on the execution host, so it passes through, as it does in Galaxy.
    """
    try:
        if configured and not asbool(configured):
            return configured
    except ValueError:
        return configured
    return f"$(mkdir -p '{remote_tmp_dir}'; echo '{remote_tmp_dir}')"


def _normalize_scheduler_options(value: Any) -> list[Any] | None:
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


def render_tapis_request(
    manifest: TapisJobManifest,
    file_inputs: list[dict[str, Any]],
    *,
    app_id: str,
    app_version: str | None,
    wrapper_remote_path: str,
    job_name: str,
    tags: list[str],
    log_config: dict[str, Any],
    job_type: str = "BATCH",
    scheduler_options: list[Any] | None = None,
    env_variables: dict[str, Any] | None = None,
    resources: dict[str, Any] | None = None,
    archive_filter: dict[str, Any] | None = None,
    archive_on_app_error: bool = True,
) -> dict[str, Any]:
    """Render a Tapis v3 Jobs ``/submit`` request from a sealed manifest.

    Pure: no ``self``, no network, no Galaxy -- so request shape is unit-testable.
    ``file_inputs`` is produced by ``staging.Stager.build_file_inputs(manifest)``
    (kept out of here so the fileInputs derivation stays the Stager's contract).

    TODO(live-tenant): the exact v3 field names/payloads below follow
    tapis.readthedocs.io but must be validated against a live CWIC tenant; the
    client module owns REST verification.
    """
    remote = manifest.remote
    parameter_set: dict[str, Any] = {
        "appArgs": [{"name": WRAPPER_APP_ARG_NAME, "arg": wrapper_remote_path}],
        "logConfig": dict(log_config),
    }
    if scheduler_options:
        parameter_set["schedulerOptions"] = list(scheduler_options)
    if env_variables:
        parameter_set["envVariables"] = [{"key": k, "value": v} for k, v in env_variables.items()]
    # Deliberately NO archiveFilter by default. The staged/ vs job/ split already
    # guarantees the archived subtree holds only produced files, and an empty
    # filter is what preserves Tapis' single-element whole-subtree archive
    # transfer -- any non-empty filter degrades it to one transfer element per
    # file (thousands for a discovered collection). Only honor an explicit
    # caller-supplied filter. NOTE the app definition must not carry one either:
    # app-level filter entries are MERGED with the request's and cannot be
    # cleared from a job request.
    if archive_filter:
        parameter_set["archiveFilter"] = archive_filter

    request: dict[str, Any] = {
        "name": job_name,
        "appId": app_id,
        "appVersion": app_version,
        "jobType": job_type,
        "execSystemId": manifest.exec_system_id,
        # staged/ holds everything staged in (and the unpacked ZIP app +
        # tapisjob.sh/env); job/ is the output dir and therefore the ONLY thing
        # archived. Keeping them siblings is what keeps staged datasets, config
        # files and env-var files (which can carry tokens) out of the
        # Galaxy-owned archive store.
        "execSystemExecDir": remote.input_root,
        "execSystemInputDir": remote.input_root,
        "execSystemOutputDir": remote.job_dir,
        "archiveSystemId": manifest.archive_system_id,
        "archiveSystemDir": manifest.archive_system_dir,
        "archiveOnAppError": bool(archive_on_app_error),
        "parameterSet": parameter_set,
        "fileInputs": list(file_inputs),
        "tags": list(tags),
    }
    if resources:
        for key in ("nodeCount", "coresPerNode", "memoryMB", "maxMinutes", "execSystemLogicalQueue"):
            if resources.get(key) is not None:
                request[key] = resources[key]
    return request


# ---------------------------------------------------------------------------
# Poll-tick planning (pure)
# ---------------------------------------------------------------------------


class WatchAction(str, Enum):
    KEEP = "keep"  # leave in the watch list, no Galaxy state change
    RUNNING = "running"  # first transition to running: set running + change_state
    FINISH = "finish"  # terminal -> Galaxy finish/check_tool_output path
    FAIL = "fail"  # terminal infrastructure failure -> fail_job
    CANCELLED = "cancelled"  # user/remote cancellation


@dataclass
class WatchPlan:
    action: WatchAction
    running: bool = False
    runner_state: str | None = None  # a JobState.runner_states member NAME, or None
    status: str | None = None
    condition: str | None = None
    message: str | None = None


def _infra_fail_message(status: TapisJobStatus, condition: TapisCondition | None) -> str:
    cond = condition.value if condition else "unknown condition"
    return f"Tapis job failed ({status.value}): {cond}"


def plan_watch_action(payload: dict[str, Any] | None, *, already_running: bool) -> WatchPlan:
    """Map a Tapis ``/status`` payload onto the monitor's next action.

    Combines states.classify_status (non-terminal ticks) with states.route_terminal
    (terminal reaping) and states.resubmit_kind (walltime/memory -> resubmission),
    keeping all of it in one pure function the runner and its tests share.
    """
    payload = payload or {}
    raw = payload.get("status")
    if raw is None:
        # No status yet -- keep watching without changing Galaxy state.
        return WatchPlan(WatchAction.KEEP, running=already_running)
    status = TapisJobStatus.coerce(str(raw))
    action = classify_status(status)
    if action == MonitorAction.MARK_RUNNING:
        return WatchPlan(WatchAction.RUNNING, running=True, status=status.value)
    if action in (MonitorAction.KEEP_QUEUED, MonitorAction.KEEP_WATCHING):
        return WatchPlan(WatchAction.KEEP, running=already_running, status=status.value)

    # Terminal: consult the condition code.
    condition = TapisCondition.coerce(payload.get("condition"))
    cond_value = condition.value if condition else None
    route = route_terminal(status, condition)
    if route == TerminalRoute.FINISH_VIA_TOOL_CHECK:
        return WatchPlan(WatchAction.FINISH, status=status.value, condition=cond_value)
    if route == TerminalRoute.CANCELLED:
        return WatchPlan(
            WatchAction.CANCELLED,
            status=status.value,
            condition=cond_value,
            message="Tapis job was cancelled.",
        )
    # INFRA_FAIL: map walltime/OOM onto Galaxy runner states so resubmit fires.
    kind = resubmit_kind(condition)
    runner_state = _RESUBMIT_RUNNER_STATE.get(kind) if kind else None
    return WatchPlan(
        WatchAction.FAIL,
        status=status.value,
        condition=cond_value,
        runner_state=runner_state,
        message=_infra_fail_message(status, condition),
    )


# ---------------------------------------------------------------------------
# Token-error messaging (pure)
# ---------------------------------------------------------------------------


API_USER_ID = "${apiUserId}"


class PerUserSystemError(RuntimeError):
    """A system the job would use does not run as the submitting user.

    Per-user separation rests on the execution and staging systems resolving
    ``effectiveUserId`` to the caller. A static value runs every user's job as
    one host account, so the runner refuses to submit rather than assume.
    """


class ReconcileUnavailable(RuntimeError):
    """We could not determine whether a prior submission for this job exists.

    Raised when the tag search itself fails. It is deliberately distinct from
    "searched and found nothing": the latter permits a submit, the former must
    never be treated as permission to submit, or a crash between the POST and
    ``set_external_id()`` becomes a second charged job running as the user.
    """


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
    }
    base = messages.get(exc.code, "Could not obtain a Tapis access token for your account.")
    system_id = exc.system_id
    if system_id:
        base = f"{base} (system: {system_id})"
    return base


# ---------------------------------------------------------------------------
# The Galaxy-coupled runner (only defined when Galaxy is importable)
# ---------------------------------------------------------------------------


class TapisJobRunner(AsynchronousJobRunner[TapisJobState]):
    """Submit/monitor/reap Galaxy jobs via the Tapis v3 Jobs API."""

    runner_name = RUNNER_NAME

    def __init__(self, app: Any, nworkers: int, **kwargs: Any) -> None:
        specs = dict(
            tapis_base_url=dict(map=str, default=None),
            tapis_tenant=dict(map=str, default=None),
            token_source=dict(map=str, default="static"),  # static | oidc
            token_map=dict(map=str, default=None),  # path to / inline JSON for static
            token_map_user_key=dict(map=str, default="email"),
            oidc_provider=dict(map=str, default="tapis"),
            service_client_id=dict(map=str, default=None),
            service_client_secret=dict(map=str, default=None),
            service_username=dict(map=str, default=None),
            # Dev only: a fixed access token (inline or a file path) used as the
            # service identity when no client credentials exist. With a single
            # user this is that user's own token.
            service_token=dict(map=str, default=None),
            generic_app_id=dict(map=str, default=None),
            generic_app_version=dict(map=str, default=None),
            remote_job_root_template=dict(map=str, default=None),
            archive_dir_template=dict(map=str, default=None),
            exec_system_id=dict(map=str, default=None),
            staging_system_id=dict(map=str, default=None),
            dataset_store_system_id=dict(map=str, default=None),
            archive_system_id=dict(map=str, default=None),
            grant_policy=dict(map=str, default="lease"),  # lease | persistent
            verify_ssl=dict(map=asbool, default=True),
            timeout=dict(map=float, default=60.0),
            # BATCH -> the exec system's scheduler (LS6/Slurm); FORK -> run
            # directly on the host (a VM), no queue. See VALID_JOB_TYPES.
            job_type=dict(map=str, default=JOB_TYPE_BATCH),
            poll_interval=dict(map=float, default=15.0),
            max_poll_failures=dict(map=int, default=5),
            external_metadata=dict(map=asbool, default=True),
            dry_run=dict(map=asbool, default=False),
            # Real submission is Phase-2, live-tenant work: command-line path
            # remoting (from_work_dir copy targets, env-var files, tool_dir)
            # is not yet fully wired, so an un-vetted live
            # submit could produce silently-wrong outputs. Require explicit
            # opt-in so that can't happen by accident.
            experimental_live_submit=dict(map=asbool, default=False),
            # Before resubmitting a job whose working dir still carries a
            # submit marker, ask Tapis whether it already has one. Escape
            # hatch because the tags search operator is not yet verified
            # against a live tenant (see client.search_jobs_by_tag); if it
            # turns out wrong, every recovered job would fail closed.
            adopt_orphaned_submissions=dict(map=asbool, default=True),
        )
        kwargs.setdefault("runner_param_specs", {})
        kwargs["runner_param_specs"].update(specs)
        super().__init__(app, nworkers, **kwargs)

        rp = self.runner_params
        self.base_url = rp["tapis_base_url"]
        self.tenant = rp["tapis_tenant"]
        self.dry_run = bool(rp["dry_run"])
        self.job_type = str(rp["job_type"]).upper()
        if self.job_type not in VALID_JOB_TYPES:
            raise ValueError(f"job_type must be one of {VALID_JOB_TYPES}, got {rp['job_type']!r}")
        self.poll_interval = float(rp["poll_interval"])
        self.max_poll_failures = int(rp["max_poll_failures"])
        self.experimental_live_submit = bool(rp["experimental_live_submit"])
        self.adopt_orphaned_submissions = bool(rp["adopt_orphaned_submissions"])
        self.external_metadata = bool(rp["external_metadata"])
        self.grant_policy = rp["grant_policy"]
        self.app_id = rp["generic_app_id"]
        self.app_version = rp["generic_app_version"]
        self.exec_system_id = rp["exec_system_id"]
        self.staging_system_id = rp["staging_system_id"] or rp["exec_system_id"]
        self.dataset_store_system_id = rp["dataset_store_system_id"]
        self.archive_system_id = rp["archive_system_id"] or rp["dataset_store_system_id"]
        self.remote_job_root_template = rp["remote_job_root_template"]
        if self.remote_job_root_template:
            # Fail at startup rather than on every job.
            build_remote_layout(self.remote_job_root_template, tapis_username="u", galaxy_job_id=0, attempt=0)
        self.archive_dir_template = rp["archive_dir_template"]
        self.service_account = rp["service_username"]
        self._token_source_kind = rp["token_source"]

        # Lazy imports: keep the module importable (for the pure helpers)
        # before the sibling transport modules land.
        self.client = TapisClient(
            self.base_url,
            self.tenant,
            verify_ssl=bool(rp["verify_ssl"]),
            timeout=float(rp["timeout"]),
        )
        self.stager = Stager(self.client, grant_policy=self.grant_policy)

        # Systems confirmed to run as the caller; a system's effectiveUserId can't
        # be changed after creation, so a positive answer never goes stale.
        self._per_user_systems: set[str] = set()
        self._static_token_source = None
        if self._token_source_kind == "static":
            self._static_token_source = StaticMapTokenSource(
                self._load_token_map(rp["token_map"]), user_key=rp["token_map_user_key"]
            )

        self.service_token_source = None
        client_id, client_secret = rp["service_client_id"], rp["service_client_secret"]
        if client_id and client_secret:
            self.service_token_source = ServiceTokenSource(
                lambda: self.client.client_credentials_token(client_id, client_secret)
            )
        elif rp["service_token"]:
            static_service_token = rp["service_token"]
            self.service_token_source = ServiceTokenSource(lambda: _read_static_token(static_service_token))

        # NOTE: no self.start() here -- DefaultJobDispatcher.start() calls
        # runner.start() (galaxy/jobs/handler.py:1224). Starting in __init__
        # would double-spawn the monitor/worker threads.
        log.debug("%s initialized (tenant=%s, dry_run=%s)", self.runner_name, self.tenant, self.dry_run)

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _load_token_map(value: str | None) -> dict[str, Any]:
        if not value:
            return {}
        if os.path.exists(value):
            with open(value) as fh:
                return cast(dict[str, Any], json.load(fh))
        return cast(dict[str, Any], json.loads(value))

    def _get_user_token(self, job: Any) -> UserTapisToken:
        """Resolve the owning user's Tapis token (typed UserTapisToken)."""
        user = getattr(job, "user", None)
        if self._token_source_kind == "static":
            if self._static_token_source is None:
                raise RuntimeError("token_source is 'static' but no token_map is configured.")
            return self._static_token_source.get_user_token(user)
        # OIDC (prod): reads/refreshes the stored provider token.
        # TODO(oidc): a background runner thread has no web transaction; build
        # a minimal trans for AuthnzManager.refresh_expiring_oidc_tokens_for_provider
        # and verify against a live deployment (PR #22484 machinery).
        authnz_manager = getattr(self.app, "authnz_manager", None)
        if authnz_manager is None:
            raise RuntimeError("token_source is 'oidc' but OIDC is not enabled in this Galaxy (enable_oidc).")
        trans = self._build_trans_for(job)
        source = OIDCTokenSource(
            trans, authnz_manager, provider=self.runner_params["oidc_provider"], tenant=self.tenant
        )
        return source.get_user_token(user)

    def _build_trans_for(self, job: Any) -> _ProxyTrans:
        # Minimal proxy so OIDCTokenSource can reach the app + sa_session.
        # TODO(oidc): confirm the exact attributes AuthnzManager needs.
        trans = _ProxyTrans(app=self.app, sa_session=self.sa_session, user=getattr(job, "user", None))
        return trans

    def _require_per_user_systems(self, user_token: UserTapisToken) -> None:
        """Refuse to submit unless the exec and staging systems run as the caller."""
        for system_id in (self.exec_system_id, self.staging_system_id):
            if not system_id or system_id in self._per_user_systems:
                continue
            try:
                system = self.client.get_system(system_id, token=user_token.access_token)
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
            self._per_user_systems.add(system_id)

    def _service_token_obj(self) -> ServiceTapisToken:
        if self.service_token_source is None:
            raise RuntimeError(
                "Tapis service credentials are not configured (service_client_id/"
                "service_client_secret); required for monitoring, finish, and grants."
            )
        return self.service_token_source.get_service_token()

    def _attempt_for(self, job: Any) -> int:
        # TODO: Galaxy has no per-job attempt counter exposed here; resubmits
        # create distinct job ids, so tags key on galaxy-job:<id>. Track a real
        # attempt once resubmission semantics are wired (reconcile.py).
        return 0

    def _release_grants_safe(self, manifest: TapisJobManifest | None, job_wrapper: Any) -> None:
        if manifest is None:
            return
        try:
            self.stager.release_dataset_paths(manifest, self._service_token_obj())
        except Exception:
            log.exception("(%s) Failed releasing Tapis dataset grants", job_wrapper.get_id_tag())

    # -- submission -------------------------------------------------------

    def queue_job(self, job_wrapper: Any) -> None:
        """Prepare (with a remote ComputeEnvironment), seal the manifest, and
        submit -- or, under dry_run, persist the manifest + rendered request
        and stop."""
        id_tag = job_wrapper.get_id_tag()

        # 1) Replicate prepare_job's deleted/not-queued guards (we bypass it).
        state = job_wrapper.get_state()
        if state == model.Job.states.DELETED:
            log.debug("(%s) Job deleted before it entered the %s queue", id_tag, self.runner_name)
            if self.app.config.cleanup_job in ("always", "onsuccess"):
                job_wrapper.cleanup()
            return
        if state != model.Job.states.QUEUED:
            log.info("(%s) Job is in state %s, skipping execution", id_tag, state)
            return

        # 2) Bounded supported surface. This is a SAFETY NET, not the routing
        #    mechanism: tools outside the surface (uploads, __DATA_FETCH__,
        #    collection operations, anything needing Galaxy's Python) are
        #    supposed to be routed to a local destination by job_conf's
        #    `tools:` mapping. Reaching here means the routing is missing, so
        #    say that -- an admin seeing "cannot be run" would go looking for
        #    a tool bug instead of fixing their config. See README "Routing".
        decision = surface.check_supported(job_wrapper)
        if not decision.supported:
            job_wrapper.fail(
                f"This tool is outside the Tapis destination's supported surface "
                f"({'; '.join(decision.reasons)}). Route it to a local destination in "
                f"job_conf (tools: - id: <tool id> / environment: <local env>); the Tapis "
                f"destination should not be the catch-all default."
            )
            return

        # 3) Staged execution REQUIRES outputs_to_working_directory. Galaxy's
        #    own docs give exactly our reason: it is "necessary ... if jobs run
        #    on a cluster and datasets can not be created by the user running
        #    the jobs (e.g. ... the jobs are run by a different user than the
        #    galaxy user)". Without it a declared output's false_path IS its
        #    real object-store path, which the remote user cannot write and
        #    which our reconstruction would have to clobber directly.
        if not getattr(job_wrapper, "outputs_to_working_directory", False):
            job_wrapper.fail(
                "The Tapis destination requires outputs_to_working_directory: true "
                "(set it on the destination, or globally). Jobs run as a different user on "
                "a remote system and cannot write directly into Galaxy's object store."
            )
            return

        job = job_wrapper.get_job()

        # 4) Owning user's Tapis token -> actionable failure, never a trace.
        try:
            user_token = self._get_user_token(job)
        except TapisTokenError as exc:
            log.info("(%s) Tapis token unavailable: %s", id_tag, exc)
            job_wrapper.fail(token_error_message(exc))
            return

        manifest: TapisJobManifest | None = None
        work = os.path.abspath(job_wrapper.working_directory)
        manifest_path = os.path.join(work, MANIFEST_FILENAME)

        # 4b) Duplicate-submit guard. This is the path a job actually takes
        #     after a handler crash between the POST and set_external_id():
        #     Galaxy sees a runner name with no external id, clears the runner
        #     name and requeues as NEW (jobs/handler.py:335) WITHOUT calling
        #     recover(). If a leftover manifest carries a submit marker, a
        #     Tapis job may already be running as this user.
        if self.adopt_orphaned_submissions and self._prior_submit_marker(manifest_path):
            try:
                existing = self._reconcile_by_tag(job)
            except ReconcileUnavailable as exc:
                log.error("(%s) Cannot confirm prior Tapis submission: %s", id_tag, exc)
                job_wrapper.fail(
                    "A previous submission attempt for this job may have reached Tapis, and "
                    "Galaxy could not confirm either way, so it was not resubmitted. Retry once "
                    "Tapis is reachable."
                )
                return
            if existing:
                log.warning(
                    "(%s) Adopting already-submitted Tapis job %s instead of resubmitting",
                    id_tag,
                    existing,
                )
                job_wrapper.set_external_id(existing)
                self._watch_existing(job_wrapper, existing, manifest_path)
                return

        try:
            attempt = self._attempt_for(job)
            tapis_username = user_token.tapis_username
            layout = build_remote_layout(
                self.remote_job_root_template,
                tapis_username=tapis_username,
                galaxy_job_id=job.id,
                attempt=attempt,
            )
            archive_dir = (
                self.archive_dir_template.format(
                    tapis_username=tapis_username, galaxy_job_id=job.id, job_id=job.id, attempt=attempt
                )
                if self.archive_dir_template
                else _posix_join("galaxy-archive", f"{job.id}-{attempt}")
            )
            manifest = TapisJobManifest(
                galaxy_job_id=job.id,
                attempt=attempt,
                tapis_tenant=self.tenant,
                tapis_username=tapis_username,
                exec_system_id=self.exec_system_id,
                staging_system_id=self.staging_system_id,
                dataset_store_system_id=self.dataset_store_system_id,
                archive_system_id=self.archive_system_id,
                archive_system_dir=archive_dir,
                remote=layout,
            )

            # 4) Prepare with the recording ComputeEnvironment (pass 1: inputs).
            compute_environment = TapisComputeEnvironment(job_wrapper, manifest, layout)
            if job_wrapper.prepare(compute_environment=compute_environment) is False:
                # Job cache hit; nothing to submit.
                return

            # 5) Container binds must resolve to *remote* dirs.
            container = self._find_container(
                job_wrapper,
                compute_working_directory=layout.working_dir,
                compute_tool_directory=layout.tools_dir,
                compute_job_directory=layout.job_dir,
                compute_tmp_directory=layout.tmp_dir,
            )
            if not container and job_wrapper.requires_containerization:
                job_wrapper.fail("Failed to find a container when required for the Tapis destination.")
                return

            # 6) Build the tool command with the remote job dir so the exit
            # code file and stdout/stderr capture resolve remotely, and with a
            # remote script_directory so tool_script.sh is invoked from where
            # it is staged.
            command_line = build_command(
                self,
                job_wrapper,
                container=container,
                include_metadata=False,
                include_work_dir_outputs=True,
                remote_command_params={"script_directory": layout.input_root},
                remote_job_directory=layout.job_dir,
            )
            # build_command still injects some Galaxy-local job-dir paths after
            # tool evaluation (from_work_dir copy targets), which the
            # ComputeEnvironment never saw. Rewrite them, then refuse to submit
            # if any local job-dir path survives -- a leftover would run against
            # a file that does not exist remotely.
            command_line = rewrite_command_paths(command_line, work, layout)
            leftovers = find_unmapped_local_paths(command_line, work)
            if leftovers:
                log.error("(%s) unmapped local paths in command line: %s", id_tag, leftovers)
                job_wrapper.fail(
                    "Galaxy generated a command line referencing local paths that cannot be "
                    "staged to the execution system: " + ", ".join(leftovers[:5])
                )
                return
            job_wrapper.runner_command_line = command_line

            # 7) Write the wrapper (prepare_job never wrote it; cli.py:80-91).
            wrapper_local = os.path.join(work, f"galaxy_{id_tag}.sh")
            exit_code_remote = _posix_join(layout.job_dir, f"galaxy_{id_tag}.ec")
            script = self.get_job_file(
                job_wrapper,
                exit_code_path=exit_code_remote,
                shell=job_wrapper.shell,
                working_directory=layout.job_dir,
                tmp_dir_creation_statement=remote_tmp_dir_creation_statement(
                    job_wrapper.get_destination_configuration("tmp_dir", None), layout.tmp_dir
                ),
            )
            leftovers = find_unmapped_local_paths(script, work)
            if leftovers:
                log.error("(%s) unmapped local paths in job script: %s", id_tag, leftovers)
                job_wrapper.fail(
                    "Galaxy generated a job script referencing local paths that cannot be "
                    "staged to the execution system: " + ", ".join(leftovers[:5])
                )
                return
            self.write_executable_script(wrapper_local, script, job_io=job_wrapper.job_io)

            # 8) Seal the manifest (pass 2: control files + expected outputs).
            wrapper_remote = self._seal_manifest(job_wrapper, manifest, layout, wrapper_local, id_tag, work)
            manifest.write(manifest_path)

            # 9) Render the Tapis request from the sealed manifest.
            file_inputs = self.stager.build_file_inputs(manifest)
            dparams = job_wrapper.job_destination.params
            request = render_tapis_request(
                manifest,
                file_inputs,
                app_id=self.app_id,
                app_version=self.app_version,
                wrapper_remote_path=wrapper_remote,
                job_type=self.job_type,
                job_name=_job_name(id_tag, attempt),
                tags=[f"galaxy-job:{job.id}", f"galaxy-attempt:{attempt}"],
                log_config={"stdoutFilename": f"galaxy_{id_tag}.o", "stderrFilename": f"galaxy_{id_tag}.e"},
                scheduler_options=_normalize_scheduler_options(dparams.get("schedulerOptions")),
                resources={
                    "nodeCount": _int_or_none(dparams.get("nodeCount")),
                    "coresPerNode": _int_or_none(dparams.get("coresPerNode")),
                    "memoryMB": _int_or_none(dparams.get("memoryMB")),
                    "maxMinutes": _int_or_none(dparams.get("maxMinutes")),
                    "execSystemLogicalQueue": dparams.get("execSystemLogicalQueue"),
                },
            )

            # 10) Validate the rendered body against Tapis' own published
            #     ReqSubmitJob schema before it ever leaves the process. Free,
            #     offline, and it turns a remote 400 -- or worse, a silently
            #     ignored misspelled field -- into a readable local failure.
            schema_problems: list[str] = []
            try:
                schema_problems = validate_submit_request(request)
            except Exception:
                log.exception("(%s) offline request validation errored; continuing", id_tag)
            if schema_problems:
                log.error(
                    "(%s) rendered Tapis request failed schema validation:\n  %s",
                    id_tag,
                    "\n  ".join(schema_problems),
                )
                job_wrapper.fail(
                    "The Tapis job request Galaxy generated is not valid against the Tapis v3 "
                    "schema: " + "; ".join(schema_problems[:5])
                )
                self._release_grants_safe(manifest, job_wrapper)
                return

            # 11) dry_run: persist request next to the manifest, do not submit.
            if self.dry_run:
                request_path = os.path.join(work, REQUEST_FILENAME)
                with open(request_path, "w") as fh:
                    json.dump(request, fh, indent=2, sort_keys=True)
                log.info("(%s) Tapis dry_run -- wrote %s and %s; not submitting", id_tag, manifest_path, request_path)
                return

            # 10b) Safety gate: live submission is unverified Phase-2 work
            #      (command-line path remoting is incomplete). Refuse rather
            #      than risk silently-wrong outputs unless explicitly enabled.
            if not self.experimental_live_submit:
                job_wrapper.fail(
                    "The Tapis runner is not yet cleared for live submission: command-line path "
                    "remoting is incomplete. Use dry_run to validate the manifest/"
                    "request, or set experimental_live_submit on the destination to iterate against "
                    "a live tenant."
                )
                self._release_grants_safe(manifest, job_wrapper)
                return

            # 11b) Nothing is staged or granted until Tapis confirms the job
            #      will actually run as this user.
            try:
                self._require_per_user_systems(user_token)
            except PerUserSystemError as exc:
                log.error("(%s) %s", id_tag, exc)
                job_wrapper.fail(
                    "This Galaxy's Tapis destination is misconfigured and cannot run jobs under your "
                    "TACC account. Please contact the Galaxy administrator."
                )
                self._release_grants_safe(manifest, job_wrapper)
                return

            # 12) Stage as the user; grant dataset READ + archive MODIFY as
            #     the service owner. Both sides of the Tapis owner path gate
            #     (inputs and archive) must be granted or the job fails at the
            #     staging or archiving stage respectively.
            service_token = self._service_token_obj()
            self.stager.stage_control_files(manifest, user_token)
            self.stager.grant_dataset_paths(manifest, service_token)
            self.stager.grant_archive_path(manifest, service_token)

            # 13) Idempotency marker BEFORE the POST; then recheck cancellation.
            manifest.submit_marker = f"{job.id}-{attempt}-{uuid.uuid4().hex}"
            manifest.write(manifest_path)
            if job_wrapper.get_state() in (model.Job.states.DELETED, model.Job.states.STOPPED):
                log.debug("(%s) Job cancelled just before submit; releasing grants", id_tag)
                self._release_grants_safe(manifest, job_wrapper)
                return

            record = self.client.submit_job(request, token=user_token.access_token)
            tapis_uuid = _extract_uuid(record)
            if not tapis_uuid:
                raise RuntimeError(f"Tapis submit returned no job uuid: {record!r}")
            manifest.tapis_job_uuid = tapis_uuid
            manifest.write(manifest_path)
            job_wrapper.set_external_id(tapis_uuid)

            # 14) Share JOB_HISTORY with the service account so monitoring can
            # poll with the service token (a service identity can't read
            # another user's job otherwise). Non-fatal on failure.
            if self.service_account:
                try:
                    self.client.share_job_history(tapis_uuid, self.service_account, token=user_token.access_token)
                except Exception:
                    log.warning(
                        "(%s/%s) JOB_HISTORY share failed; service-token polling may 401 -- flagged for "
                        "reconciliation",
                        id_tag,
                        tapis_uuid,
                    )
        except Exception:
            log.exception("(%s) Failure preparing/submitting Tapis job", id_tag)
            self._release_grants_safe(manifest, job_wrapper)
            job_wrapper.fail("Failure submitting job to Tapis", exception=True)
            return

        # 16) Watch it. (Outside the try so a post-submit error can't re-fail
        #     an already-submitted job.)
        ajs = TapisJobState(
            job_wrapper=job_wrapper,
            job_destination=job_wrapper.job_destination,
            files_dir=work,
            job_id=tapis_uuid,
            tapis_uuid=tapis_uuid,
            manifest=manifest,
            manifest_path=manifest_path,
            next_poll_at=datetime.now(UTC),
        )
        ajs.old_state = model.Job.states.NEW
        ajs.running = False
        log.info("(%s) submitted to Tapis with uuid %s", id_tag, tapis_uuid)
        self.monitor_queue.put(ajs)

    def _seal_manifest(
        self,
        job_wrapper: Any,
        manifest: TapisJobManifest,
        layout: RemoteLayout,
        wrapper_local: str,
        id_tag: int | str,
        work: str,
    ) -> str:
        """Seal the manifest: control files + every expected output.

        The remote job dir mirrors the local working dir, so a file's remote
        path (and its archive-relative path) is just its relpath under the
        local working dir joined onto the remote job dir.
        """

        def rel(local_path: str) -> str:
            return os.path.relpath(os.path.abspath(local_path), work).replace(os.sep, "/")

        def remote_control(local_path: str) -> str:
            # Control files are staged IN, so they live under the input root
            # (staged/), NOT under job_dir -- job_dir is execSystemOutputDir
            # and everything under it is archived back to the Galaxy-owned
            # store. Tapis also roots every fileInputs targetPath at the input
            # dir, so a control file outside it cannot even be expressed.
            return _posix_join(layout.input_root, rel(local_path))

        def source_url(local_path: str) -> str:
            # Control files are uploaded (as the user) to the staging system;
            # stage_control_files honors this exact tapis_source_url.
            # TODO(root-dir): the staging system's rootDir may differ from the
            # exec system's; make the staging root configurable if so.
            return tapis_url(manifest.staging_system_id, remote_control(local_path))

        # Wrapper (the appArgs target).
        wrapper_remote = manifest.add_staged_file(
            StagedFile(
                role=StagedFileRole.WRAPPER,
                local_path=wrapper_local,
                tapis_source_url=source_url(wrapper_local),
                remote_path=remote_control(wrapper_local),
            )
        )

        # tool_script.sh (absent when shell == none).
        tool_script = os.path.join(work, "tool_script.sh")
        if os.path.exists(tool_script):
            manifest.add_staged_file(
                StagedFile(
                    role=StagedFileRole.TOOL_SCRIPT,
                    local_path=tool_script,
                    tapis_source_url=source_url(tool_script),
                    remote_path=remote_control(tool_script),
                )
            )

        # Config files (job_wrapper.extra_filenames -- absolute local paths).
        for config_path in list(getattr(job_wrapper, "extra_filenames", []) or []):
            if os.path.exists(config_path):
                manifest.add_staged_file(
                    StagedFile(
                        role=StagedFileRole.CONFIG_FILE,
                        local_path=config_path,
                        tapis_source_url=source_url(config_path),
                        remote_path=remote_control(config_path),
                    )
                )

        # TODO(env/required): environment setup files and tool required_files
        # are not yet inventoried here; add as the supported surface expands.

        # from_work_dir outputs.
        try:
            work_dir_outputs = self.get_work_dir_outputs(
                job_wrapper, tool_working_directory=job_wrapper.tool_working_directory
            )
        except Exception:
            log.exception("(%s) get_work_dir_outputs failed during seal", id_tag)
            work_dir_outputs = []
        for source_file, destination in work_dir_outputs:
            manifest.add_expected_output(
                ExpectedOutput(
                    kind=ExpectedOutputKind.FROM_WORK_DIR,
                    remote_path_or_pattern=rel(source_file),
                    galaxy_destination=str(destination),
                )
            )

        # Declared outputs.
        for dataset_path in job_wrapper.job_io.get_output_fnames():
            local_dest = dataset_path.false_path or dataset_path.real_path
            if _within(local_dest, work):
                remote_rel = rel(local_dest)
            else:
                remote_rel = _posix_join("outputs", os.path.basename(local_dest))
            manifest.add_expected_output(
                ExpectedOutput(
                    kind=ExpectedOutputKind.DECLARED,
                    remote_path_or_pattern=remote_rel,
                    galaxy_destination=local_dest,
                    dataset_id=getattr(dataset_path, "dataset_id", None),
                )
            )

        # Declared-output list for the launcher to pre-create remotely.
        # Galaxy creates zero-length outputs locally before a job runs and
        # some tools rely on that; a missing file also makes collection fail
        # for a reason unrelated to the tool. Staged (not archived).
        declared_rels = [
            out.remote_path_or_pattern
            for out in manifest.outputs_by_kind(ExpectedOutputKind.DECLARED)
            if out.remote_path_or_pattern
        ]
        if declared_rels:
            touch_list_local = os.path.join(work, "galaxy_declared_outputs.txt")
            try:
                with open(touch_list_local, "w") as fh:
                    fh.write("\n".join(declared_rels) + "\n")
                manifest.add_staged_file(
                    StagedFile(
                        role=StagedFileRole.CONFIG_FILE,
                        local_path=touch_list_local,
                        tapis_source_url=source_url(touch_list_local),
                        remote_path=remote_control(touch_list_local),
                    )
                )
            except OSError:
                log.exception("(%s) could not write declared-output list", id_tag)

        # Fixed outputs. Do NOT seed the exit code from Tapis remoteResultInfo
        # -- a missing .ec reads as 0 (output_collect.py:620); the wrapper
        # writes the real one.
        manifest.add_expected_output(
            ExpectedOutput(
                ExpectedOutputKind.EXIT_CODE,
                f"galaxy_{id_tag}.ec",
                galaxy_destination=default_exit_code_file(work, id_tag),
            )
        )
        manifest.add_expected_output(
            ExpectedOutput(
                ExpectedOutputKind.TOOL_STDOUT,
                "outputs/tool_stdout",
                galaxy_destination=os.path.join(work, "outputs", "tool_stdout"),
            )
        )
        manifest.add_expected_output(
            ExpectedOutput(
                ExpectedOutputKind.TOOL_STDERR,
                "outputs/tool_stderr",
                galaxy_destination=os.path.join(work, "outputs", "tool_stderr"),
            )
        )
        manifest.add_expected_output(
            ExpectedOutput(
                ExpectedOutputKind.JOB_STDOUT,
                f"galaxy_{id_tag}.o",
                galaxy_destination=os.path.join(work, f"galaxy_{id_tag}.o"),
            )
        )
        manifest.add_expected_output(
            ExpectedOutput(
                ExpectedOutputKind.JOB_STDERR,
                f"galaxy_{id_tag}.e",
                galaxy_destination=os.path.join(work, f"galaxy_{id_tag}.e"),
            )
        )
        version_path = getattr(job_wrapper.job_io, "version_path", None)
        if version_path:
            remote_rel = (
                rel(version_path)
                if _within(version_path, work)
                else _posix_join("outputs", os.path.basename(version_path))
            )
            manifest.add_expected_output(
                ExpectedOutput(
                    ExpectedOutputKind.VERSION_FILE,
                    remote_rel,
                    galaxy_destination=version_path,
                )
            )
        manifest.add_expected_output(
            ExpectedOutput(
                ExpectedOutputKind.METADATA_DIR,
                "metadata",
                galaxy_destination=os.path.join(work, "metadata"),
            )
        )

        manifest.seal()
        return wrapper_remote

    # -- monitoring -------------------------------------------------------

    def check_watched_item(self, ajs: Any) -> Any | None:
        """Poll one job (per-job backoff) and route on the result.

        Polls with the *service* token; a running transition sets Galaxy
        RUNNING; a terminal state routes through states.route_terminal to
        either the finish/check_tool_output path or fail_job.
        """
        now = datetime.now(UTC)
        if ajs.next_poll_at is not None and now < ajs.next_poll_at:
            return ajs

        id_tag = ajs.job_wrapper.get_id_tag()
        try:
            payload = self.client.get_status(ajs.tapis_uuid, token=self._service_token_obj().access_token)
            ajs.poll_failures = 0
        except Exception as svc_exc:
            # A service identity can't read another user's job unless the
            # JOB_HISTORY share succeeded at submit. Fall back to the owner's
            # token while it is valid; if neither can read the job for a
            # bounded number of ticks, fail it (flagged for reconciliation)
            # rather than polling an unreadable job forever.
            payload = None
            try:
                user_token = self._get_user_token(ajs.job_wrapper.get_job())
                payload = self.client.get_status(ajs.tapis_uuid, token=user_token.access_token)
                ajs.poll_failures = 0
            except Exception as user_exc:
                ajs.poll_failures += 1
                log.warning(
                    "(%s/%s) status poll failed with service and owner token (%d/%d): %s / %s",
                    id_tag,
                    ajs.tapis_uuid,
                    ajs.poll_failures,
                    self.max_poll_failures,
                    svc_exc,
                    user_exc,
                )
                if ajs.poll_failures >= self.max_poll_failures:
                    ajs.stop_job = False
                    ajs.fail_message = (
                        "Unable to read Tapis job status: neither the service identity (the JOB_HISTORY "
                        "share may have failed at submit) nor the owner's token could poll the job."
                    )
                    self._release_grants_safe(getattr(ajs, "manifest", None), ajs.job_wrapper)
                    self.mark_as_failed(ajs)
                    return None
                ajs.next_poll_at = now + timedelta(seconds=self.poll_interval)
                return ajs

        assert payload is not None
        ajs.last_tapis_status = payload.get("status")
        ajs.next_poll_at = now + timedelta(seconds=self.poll_interval)
        plan = plan_watch_action(payload, already_running=bool(ajs.running))

        if plan.action == WatchAction.RUNNING:
            if not ajs.running:
                ajs.running = True
                ajs.job_wrapper.change_state(model.Job.states.RUNNING)
            return ajs
        if plan.action == WatchAction.KEEP:
            return ajs
        if plan.action == WatchAction.FINISH:
            self.mark_as_finished(ajs)
            return None
        if plan.action == WatchAction.CANCELLED:
            # If Galaxy already handled the stop, don't double-fail it.
            if ajs.job_wrapper.get_state() in (
                model.Job.states.DELETED,
                model.Job.states.DELETING,
                model.Job.states.STOPPED,
            ):
                self._release_grants_safe(getattr(ajs, "manifest", None), ajs.job_wrapper)
                return None
            ajs.stop_job = False
            ajs.fail_message = plan.message
            # finish_job releases grants on the success path; terminal
            # failure/cancellation reap here, so release the grants here too
            # or they leak and the lease refcount is corrupted.
            self._release_grants_safe(getattr(ajs, "manifest", None), ajs.job_wrapper)
            self.mark_as_failed(ajs)
            return None

        # WatchAction.FAIL -- infrastructure failure, job already terminal.
        ajs.stop_job = False
        if plan.runner_state:
            ajs.runner_state = getattr(JobState.runner_states, plan.runner_state, None)
        if plan.message:
            ajs.fail_message = plan.message
        self._release_grants_safe(getattr(ajs, "manifest", None), ajs.job_wrapper)
        self.mark_as_failed(ajs)
        return None

    # -- finish -----------------------------------------------------------

    def finish_job(self, ajs: Any) -> None:
        """Reconstruct the local job dir from the Tapis archive, set metadata
        externally, then hand to the stock finish path (check_tool_output)."""
        manifest = ajs.manifest
        job_wrapper = ajs.job_wrapper
        try:
            # Archive lives on the Galaxy-owned static store -> service token.
            token = self._service_token_obj().access_token
            OutputReconstructor(self.client).reconstruct(manifest, job_wrapper, token=token)
            if self.external_metadata:
                # LS6 has no Galaxy venv, so metadata is set externally after
                # outputs are locally accessible and before finish.
                self._handle_metadata_externally(job_wrapper, resolve_requirements=True)
        except MissingExitCodeError as exc:
            log.error("(%s) Tapis archive has no exit code: %s", job_wrapper.get_id_tag(), exc)
            ajs.stop_job = False
            ajs.fail_message = (
                "The Tapis job archive contains no exit code, so Galaxy cannot tell whether the "
                "tool succeeded. Treating this as a failure rather than assuming success."
            )
            self._release_grants_safe(manifest, job_wrapper)
            self.mark_as_failed(ajs)
            return
        except Exception:
            log.exception("(%s) Tapis output reconstruction failed", job_wrapper.get_id_tag())
            # The remote job is already terminal (FINISHED) -- don't let
            # fail_job try to cancel a dead job. Release grants once, here.
            ajs.stop_job = False
            ajs.fail_message = "Failed to retrieve job outputs from the Tapis archive."
            self._release_grants_safe(manifest, job_wrapper)
            self.mark_as_failed(ajs)
            return

        try:
            super().finish_job(ajs)
        finally:
            self._release_grants_safe(manifest, job_wrapper)

    # -- stop / recover ---------------------------------------------------

    def stop_job(self, job_wrapper: Any) -> None:
        job = job_wrapper.get_job()
        tapis_uuid = job.get_job_runner_external_id()
        if not tapis_uuid:
            return
        token = None
        try:
            token = self._get_user_token(job).access_token
        except TapisTokenError:
            # Owner token gone (logout/revoked). JOB_HISTORY sharing does NOT
            # confer cancel rights, so this only works if the service account
            # is a tenant admin -- a documented gap (design: monitor auth).
            try:
                token = self._service_token_obj().access_token
            except Exception:
                token = None
        if token is None:
            log.warning("(%s/%s) No token available to cancel Tapis job", job.id, tapis_uuid)
            return
        try:
            self.client.cancel_job(tapis_uuid, token=token)
            log.debug("(%s/%s) cancel requested", job.id, tapis_uuid)
        except Exception:
            log.exception("(%s/%s) Failed to cancel Tapis job", job.id, tapis_uuid)
        # Best-effort grant release from the persisted manifest.
        manifest_path = os.path.join(job_wrapper.working_directory, MANIFEST_FILENAME)
        if os.path.exists(manifest_path):
            try:
                self._release_grants_safe(TapisJobManifest.read(manifest_path), job_wrapper)
            except Exception:
                log.exception("(%s/%s) grant release on stop failed", job.id, tapis_uuid)

    def recover(self, job: Any, job_wrapper: Any) -> None:
        tapis_uuid = job.get_job_runner_external_id()
        working_dir = job_wrapper.working_directory
        manifest_path = os.path.join(working_dir, MANIFEST_FILENAME)
        manifest = None
        if os.path.exists(manifest_path):
            try:
                manifest = TapisJobManifest.read(manifest_path)
            except Exception:
                log.exception("(%s) Could not read manifest during recovery", job.id)

        if not tapis_uuid:
            # Crash between the submit_marker write and the external-id commit.
            # NB: Galaxy usually does NOT route this case here -- handler.py:335
            # clears job_runner_name and requeues as NEW without calling
            # recover() -- so queue_job carries the same guard. Keep both.
            if manifest is not None and manifest.submit_marker:
                try:
                    tapis_uuid = self._reconcile_by_tag(job)
                except ReconcileUnavailable as exc:
                    # A marker exists, so a Tapis job may be running as the
                    # user. Requeueing here could double-charge the allocation
                    # and orphan the first job; refuse and let an admin look.
                    log.error("(%s) Cannot confirm prior Tapis submission: %s", job.id, exc)
                    job_wrapper.fail(
                        "Galaxy could not determine whether this job was already submitted to "
                        "Tapis before the handler restarted, so it was not resubmitted. Retry "
                        "once Tapis is reachable."
                    )
                    return
            if not tapis_uuid:
                log.warning("(%s) No Tapis uuid on recovery; requeueing", job.id)
                self.put(job_wrapper)
                return

        ajs = TapisJobState(
            job_wrapper=job_wrapper,
            job_destination=job_wrapper.job_destination,
            files_dir=working_dir,
            job_id=tapis_uuid,
            tapis_uuid=tapis_uuid,
            manifest=manifest,
            manifest_path=manifest_path,
            next_poll_at=datetime.now(UTC),
        )
        if job.state in (model.Job.states.RUNNING, model.Job.states.STOPPED):
            ajs.old_state = model.Job.states.RUNNING
            ajs.running = True
        else:
            ajs.old_state = model.Job.states.QUEUED
            ajs.running = False
        self.monitor_queue.put(ajs)

    @staticmethod
    def _prior_submit_marker(manifest_path: str) -> bool:
        """True if a leftover manifest shows a previous attempt reached the POST.

        A marker with no uuid is exactly the crash window: the marker is
        written immediately before ``submit_job`` and the uuid immediately
        after, so this pair means "may or may not have been submitted".
        """
        if not os.path.exists(manifest_path):
            return False
        try:
            prior = TapisJobManifest.read(manifest_path)
        except Exception:
            # An unreadable manifest is not evidence of a submission; the
            # marker check is a fast path, not the only safety net.
            log.exception("Could not read prior manifest at %s", manifest_path)
            return False
        return bool(prior.submit_marker) and not prior.tapis_job_uuid

    def _watch_existing(self, job_wrapper: Any, tapis_uuid: str, manifest_path: str) -> None:
        """Put an already-submitted job back under the monitor without resubmitting."""
        manifest = None
        if os.path.exists(manifest_path):
            try:
                manifest = TapisJobManifest.read(manifest_path)
            except Exception:
                log.exception("(%s) Could not read manifest while adopting", job_wrapper.get_id_tag())
        ajs = TapisJobState(
            job_wrapper=job_wrapper,
            job_destination=job_wrapper.job_destination,
            files_dir=job_wrapper.working_directory,
            job_id=tapis_uuid,
            tapis_uuid=tapis_uuid,
            manifest=manifest,
            manifest_path=manifest_path,
            next_poll_at=datetime.now(UTC),
        )
        ajs.old_state = model.Job.states.QUEUED
        ajs.running = False
        self.monitor_queue.put(ajs)

    def _reconcile_by_tag(self, job: Any) -> str | None:
        """Return the uuid of an already-submitted job, or None if there is none.

        Raises :class:`ReconcileUnavailable` if the search could not be
        performed -- callers must not read that as "no prior submission".
        """
        try:
            token = self._service_token_obj().access_token
            matches = self.client.search_jobs_by_tag(f"galaxy-job:{job.id}", token=token)
        except Exception as exc:
            log.exception("(%s) tag-search reconciliation failed", job.id)
            raise ReconcileUnavailable(str(exc)) from exc
        for record in matches or []:
            found = _extract_uuid(record)
            if found:
                return found
        return None


class _ProxyTrans:
    """Minimal transaction-shaped object for the OIDC token source.

    TODO(oidc): validate the required surface against AuthnzManager on a live
    deployment; a runner thread has no real web transaction.
    """

    def __init__(self, *, app: Any, sa_session: Any, user: Any) -> None:
        self.app = app
        self.sa_session = sa_session
        self.user = user


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _within(path: str, directory: str) -> bool:
    try:
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(directory))
    except ValueError:
        return False
    return not rel.startswith(os.pardir + os.sep) and rel != os.pardir


def _extract_uuid(record: Any) -> str | None:
    if not isinstance(record, dict):
        return None
    if record.get("uuid"):
        return str(record["uuid"])
    result = record.get("result")
    if isinstance(result, dict):
        return result.get("uuid")
    return None
