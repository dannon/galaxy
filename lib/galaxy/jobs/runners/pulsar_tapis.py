"""Run Galaxy jobs through Pulsar with Tapis as the transport, as the job's owner.

Pulsar's client side still stages, rewrites paths and collects outputs; every
remote call goes through the Tapis Files and Jobs APIs with the user's own token
(see ``galaxy.jobs.runners.util.tapis.pulsar_client``).
"""

import logging
import os
import posixpath
import tempfile
import threading
import time
from datetime import timedelta
from typing import (
    Any,
    Protocol,
    TYPE_CHECKING,
)

from pulsar.client.exceptions import PulsarClientTransportError
from sqlalchemy.exc import SQLAlchemyError

from galaxy import model
from galaxy.jobs.runners import (
    AsynchronousJobState,
    ContainerRequiredException,
    JobState,
    RunnerParams,
)
from galaxy.jobs.runners.pulsar import (
    PARAMETER_SPECIFICATION_IGNORED,
    PulsarJobRunner,
)
from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisClient,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.local_client import LocalTapisClient
from galaxy.jobs.runners.util.tapis.pulsar_client import (
    AmbiguousSubmission,
    TapisIdentity,
    TapisPulsarClientManager,
    TapisPulsarJobClient,
)
from galaxy.jobs.runners.util.tapis.scratch import (
    normalize_jobs_subdir,
    ScratchRootResolver,
)
from galaxy.jobs.runners.util.tapis.systems import (
    PER_USER_SYSTEM_FAILURE,
    PerUserSystemError,
    require_per_user_system,
)
from galaxy.jobs.runners.util.tapis.testing import FakeTokenSource
from galaxy.jobs.runners.util.tapis.tokens import (
    load_token_map,
    OIDCTokenSource,
    require_header_safe_token,
    RunnerTrans,
    StaticMapTokenSource,
    TapisTokenError,
    TapisTokenSource,
    token_error_message,
    UserTapisToken,
)
from galaxy.tool_util.deps.container_classes import (
    Container,
    HasDockerLikeVolumes,
    preprocess_volumes,
)
from galaxy.tool_util.deps.container_volumes import DockerVolume
from galaxy.util import (
    asbool,
    specs,
)

if TYPE_CHECKING:
    from galaxy.app import GalaxyManagerApplication
    from galaxy.job_execution.compute_environment import ComputeEnvironment
    from galaxy.jobs import MinimalJobWrapper

log = logging.getLogger(__name__)

__all__ = ("PulsarTapisJobRunner",)

SCRATCH_UNRESOLVED = TapisTokenError.SCRATCH_UNRESOLVED
# Holds the galaxy package, for a far side that runs from Galaxy's own venv.
GALAXY_LIB = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, os.pardir))

TAPIS_PARAM_SPECS: dict[str, dict[str, Any]] = dict(
    tapis_base_url=dict(map=specs.to_str_or_none, default=None),
    tapis_tenant=dict(map=specs.to_str_or_none, default=None),
    token_source=dict(map=str, valid=specs.is_in("static", "oidc", "fake"), default="static"),
    # A path to, or inline JSON of, Galaxy user -> Tapis identity; for token_source static.
    token_map=dict(map=specs.to_str_or_none, default=None),
    token_map_user_key=dict(map=str, default="email"),
    oidc_provider=dict(map=str, default="tapis"),
    exec_system_id=dict(map=specs.to_str_or_none, default=None),
    generic_app_id=dict(map=specs.to_str_or_none, default=None),
    generic_app_version=dict(map=specs.to_str_or_none, default=None),
    pulsar_venv=dict(map=specs.to_str_or_none, default=None),
    # The Pulsar staging root for every user's jobs; set, it skips the per-user scratch lookup.
    jobs_directory=dict(map=specs.to_str_or_none, default=None),
    jobs_subdir=dict(map=str, default="galaxy/pulsar"),
    scratch_cache_path=dict(map=specs.to_str_or_none, default=None),
    tapis_client=dict(map=str, valid=specs.is_in("http", "local"), default="http"),
    # Seconds between one job's Tapis status checks; Galaxy's monitor loop runs about once a second.
    tapis_status_poll_interval=dict(map=float, default=30.0),
    # Seconds a watched job's owner may have no usable token before Galaxy gives up on the job.
    tapis_token_error_grace=dict(map=float, default=21600.0),
)
# A shared tenant shouldn't see a status call per job more often than this.
MIN_STATUS_POLL_INTERVAL = 5.0
# How long to keep retrying a cancel Tapis couldn't be reached for.
CANCEL_RETRY_WINDOW = 3600.0

# Runner param -> the destination param the client reads; a destination may set its own.
_CLIENT_DEFAULTS = {
    "exec_system_id": "exec_system_id",
    "generic_app_id": "app_id",
    "generic_app_version": "app_version",
    "pulsar_venv": "pulsar_venv",
}


TRANSIENT_QUEUE_FAILURE = "Tapis was unreachable while preparing this job; try again."
OUTPUTS_TO_WORKING_DIRECTORY_FAILURE = (
    "This Galaxy's Tapis destination sets outputs_to_working_directory, which the Tapis Pulsar runner "
    "can't collect outputs from. Please contact the Galaxy administrator."
)

# Besides the job's own Pulsar directory, what a container may bind on any execution system.
DEFAULT_BIND_PREFIXES = ("/cvmfs", "/tmp")

# Pulsar statuses a stopped job can be polled in that mean the Tapis job is over.
_ENDED_STATUSES = ("failed", "lost")


class ScratchResolver(Protocol):
    def resolve(self, tapis_username: str, token: UserTapisToken) -> str: ...


def _allowed_bind_prefixes(container: Container, job_directory: str | None) -> list[str]:
    configured = container.destination_info.get("tapis_allowed_bind_prefixes") or []
    if isinstance(configured, str):
        configured = configured.split(",")
    prefixes = [*DEFAULT_BIND_PREFIXES, *(prefix.strip() for prefix in configured)]
    if job_directory:
        prefixes.append(job_directory)
    return [posixpath.normpath(prefix) for prefix in prefixes if prefix]


def _is_under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _unreachable(path: str, prefixes: list[str]) -> str | None:
    normalized = posixpath.normpath(path)
    return None if any(_is_under(normalized, prefix) for prefix in prefixes) else normalized


def unreachable_container_binds(container: Container, job_directory: str | None) -> list[str]:
    """Bind sources the execution system can't have.

    Galaxy builds the container command for the far side, but its default volumes
    include Galaxy-host directories such as ``tool_data_path``.
    """
    if not isinstance(container, HasDockerLikeVolumes):
        return []
    prefixes = _allowed_bind_prefixes(container, job_directory)
    unreachable = []
    # The same expansion containerize_command does, so these are the binds the job gets.
    volumes = container._expand_volume_str(container.prop("volumes", "$defaults"))
    for volume in preprocess_volumes(volumes, container.container_type):
        host_path = DockerVolume.from_str(volume).host_path
        # Variables Galaxy doesn't know are left for the job's shell to fill in.
        if host_path and not host_path.startswith("$") and (path := _unreachable(host_path, prefixes)):
            unreachable.append(path)
    return unreachable


def unreachable_container_image(
    container: Container, job_directory: str | None, compute_environment: "ComputeEnvironment | None" = None
) -> str | None:
    """The image path, when the image is a file the execution system can't have."""
    if not container.image_identifier_is_path:
        return None
    # PulsarJobRunner applies a destination's container path rewrite after this check runs.
    image = container.container_id
    if compute_environment is not None:
        image = compute_environment.container_path_rewrite(image) or image
    return _unreachable(image, _allowed_bind_prefixes(container, job_directory))


class PulsarTapisJobRunner(PulsarJobRunner):
    """Pulsar runner whose client stages, launches and polls through Tapis as the job's owner."""

    runner_name = "PulsarTapisRunner"
    use_mq = False
    poll = True

    destination_defaults = dict(
        default_file_action="transfer",
        rewrite_parameters="true",
        dependency_resolution="none",
        remote_metadata="false",
        remote_container_handling="false",
        # With rewrite_parameters, Pulsar maps an output under Galaxy's job directory to the
        # remote working/, but only collects outputs from the remote outputs/.
        outputs_to_working_directory="false",
        url=PARAMETER_SPECIFICATION_IGNORED,
        private_token=PARAMETER_SPECIFICATION_IGNORED,
    )

    def __init__(self, app: "GalaxyManagerApplication", nworkers: int, **kwds: Any) -> None:
        # PulsarJobRunner passes its own param specs and would reject these; it also
        # debug-logs what's left, and an inline token_map holds tokens.
        tapis_kwds = {name: kwds.pop(name) for name in list(kwds) if name in TAPIS_PARAM_SPECS}
        super().__init__(app, nworkers, **kwds)
        self.tapis_params = RunnerParams(specs=TAPIS_PARAM_SPECS, params=tapis_kwds)
        params = self.tapis_params
        if params["tapis_client"] == "http" and not params["tapis_base_url"]:
            raise ValueError("The Tapis Pulsar runner requires 'tapis_base_url'")
        # Either half alone is a mistake: a fake token sent to a real tenant, or a real
        # user's token handed to a client that runs jobs on the Galaxy host.
        if (params["tapis_client"] == "local") != (params["token_source"] == "fake"):
            raise ValueError("tapis_client 'local' and token_source 'fake' must be used together")
        poll_interval = params["tapis_status_poll_interval"]
        floor = MIN_STATUS_POLL_INTERVAL if params["tapis_client"] == "http" else 0.0
        if poll_interval < floor:
            raise ValueError(f"tapis_status_poll_interval must be at least {floor:g} seconds")
        self._clock = time.monotonic
        # Galaxy job id -> when that job may next ask Tapis for its status.
        self._next_status_poll: dict[int, float] = {}
        # Galaxy job id -> the client finish_job already read the final status with, for the
        # length of that finish_job call.
        self._finishing_clients: dict[int, TapisPulsarJobClient] = {}
        # Galaxy job id -> the identity queue_job resolved, for the length of that call.
        self._queueing_identities: dict[int, TapisIdentity] = {}
        # Galaxy job id -> when polling first failed to get its owner a token, and the message
        # for the user. Monotonic, so a Galaxy restart starts the grace over.
        self._token_errors: dict[int, tuple[float, str]] = {}
        # Tapis job uuid -> (job wrapper, when to try its cancel next, when to give up). Keyed by
        # uuid, not job, so a resubmitted job's next attempt is never the one cancelled. stop_job
        # adds to it from outside the monitor thread.
        self._pending_cancels: dict[str, tuple[MinimalJobWrapper, float, float]] = {}
        self._pending_cancels_lock = threading.Lock()
        self._token_source = self._build_token_source()
        # Looks up each user's scratch root when no jobs_directory is configured.
        self.scratch_resolver: ScratchResolver | None = None
        # Exec systems already confirmed to run jobs as the submitting user.
        self._per_user_systems: set[str] = set()

    def _build_token_source(self) -> TapisTokenSource | None:
        """The configured token source, or ``None`` for OIDC, which is built per job."""
        params = self.tapis_params
        kind = params["token_source"]
        if kind == "static":
            if not params["token_map"]:
                raise ValueError("token_source 'static' requires 'token_map'")
            return StaticMapTokenSource(load_token_map(params["token_map"]), user_key=params["token_map_user_key"])
        if kind == "oidc":
            if not params["tapis_tenant"]:
                raise ValueError("token_source 'oidc' requires 'tapis_tenant'")
            return None
        if kind == "fake":
            return FakeTokenSource()
        raise ValueError(f"Unknown token_source {kind!r}")

    def _init_client_manager(self) -> None:
        # PulsarJobRunner.shutdown() reads this; nothing runs Pulsar in Galaxy here.
        self.pulsar_app = None
        params = self.tapis_params
        if params["tapis_client"] == "local":
            local_client = LocalTapisClient(python_path=GALAXY_LIB)
            self.client_manager = TapisPulsarClientManager(local_client, wrapper_pythonpath=local_client.python_path)
            return
        tapis_client = TapisClient(params["tapis_base_url"], params["tapis_tenant"] or "")
        self.client_manager = TapisPulsarClientManager(tapis_client)
        if not params["jobs_directory"]:
            self.scratch_resolver = ScratchRootResolver(
                tapis_client,
                tenant=params["tapis_tenant"] or "",
                exec_system_id=params["exec_system_id"] or "",
                app_id=params["generic_app_id"] or "",
                app_version=params["generic_app_version"] or "",
                cache_path=params["scratch_cache_path"] or self._default_scratch_cache_path(),
                jobs_subdir=params["jobs_subdir"],
            )

    def _default_scratch_cache_path(self) -> str:
        data_dir = getattr(self.app.config, "data_dir", None) or tempfile.gettempdir()
        return os.path.join(data_dir, "tapis_scratch_roots.json")

    def _user_token(self, job: model.Job) -> UserTapisToken:
        user = job.user
        if self._token_source is not None:
            return self._token_source.get_user_token(user)
        authnz_manager = getattr(self.app, "authnz_manager", None)
        if authnz_manager is None:
            raise RuntimeError("token_source 'oidc' needs OIDC enabled in this Galaxy (enable_oidc)")
        trans = RunnerTrans(app=self.app, sa_session=self.sa_session, user=user)
        source = OIDCTokenSource(
            trans, authnz_manager, provider=self.tapis_params["oidc_provider"], tenant=self.tapis_params["tapis_tenant"]
        )
        return source.get_user_token(user)

    def _tapis_identity(self, job: model.Job) -> TapisIdentity:
        """Who the job runs as and where its Pulsar directories live; never stored anywhere."""
        user_token = self._user_token(job)
        require_header_safe_token(user_token.access_token)
        if user_token.is_expiring(timedelta(0)):
            # Tapis would answer 401, which reads as transient, for as long as anyone kept asking.
            raise TapisTokenError(TapisTokenError.REFRESH_FAILED, "access token has expired")
        jobs_directory = self.tapis_params["jobs_directory"]
        if not jobs_directory:
            if self.scratch_resolver is None:
                raise TapisTokenError(
                    SCRATCH_UNRESOLVED, "no jobs_directory configured and no scratch resolver to find one"
                )
            try:
                scratch = self.scratch_resolver.resolve(user_token.tapis_username, user_token)
            except (TapisTokenError, TapisTransientError):
                raise
            except Exception as exc:
                # Polling only keeps watching through token and transient errors, and a
                # failed lookup (say, an unreadable cache file) shouldn't end a running job.
                detail = str(exc).replace(user_token.access_token, "<token>")
                # Not chained: the cause's text is exactly what was just scrubbed.
                raise TapisTokenError(
                    SCRATCH_UNRESOLVED, f"scratch lookup failed: {type(exc).__name__}: {detail}"
                ) from None
            jobs_directory = posixpath.join(scratch, normalize_jobs_subdir(self.tapis_params["jobs_subdir"]))
        return TapisIdentity(
            username=user_token.tapis_username, token=user_token.access_token, jobs_directory=jobs_directory
        )

    def queue_job(self, job_wrapper: "MinimalJobWrapper") -> None:
        if job_wrapper.get_state() != model.Job.states.QUEUED:
            # As prepare_job's guard: a deleted job must not be adopted, nor Tapis asked about it.
            super().queue_job(job_wrapper)
            return
        if asbool(job_wrapper.job_destination.params.get("outputs_to_working_directory", False)):
            # destination_defaults turns it off unless a destination asks for it; Galaxy would then
            # finish the job ok with an empty dataset (see the comment on the default).
            log.error("(%s) Tapis Pulsar destination sets outputs_to_working_directory", job_wrapper.job_id)
            self._queue_fail_job(job_wrapper, OUTPUTS_TO_WORKING_DIRECTORY_FAILURE)
            return
        job = job_wrapper.get_job()
        try:
            identity = self._tapis_identity(job)
        except TapisTokenError as exc:
            # PulsarJobRunner would fail this as a bare "Job failed"; the user can act on the reason.
            log.info("(%s) Tapis token unavailable: %s", job_wrapper.job_id, exc)
            job_wrapper.fail(token_error_message(exc))
            return
        except TapisTransientError as exc:
            log.warning("(%s) Tapis unreachable while queueing: %s", job_wrapper.job_id, exc)
            self._queue_fail_job(job_wrapper, TRANSIENT_QUEUE_FAILURE)
            return
        except RuntimeError as exc:
            log.error("(%s) Tapis Pulsar runner is misconfigured: %s", job_wrapper.job_id, exc)
            self._queue_fail_job(
                job_wrapper,
                f"This Galaxy's Tapis destination is misconfigured ({exc}). Please contact the Galaxy administrator.",
            )
            return
        exec_system_id = self._client_params(job_wrapper.job_destination.params).get("exec_system_id")
        if exec_system_id and exec_system_id not in self._per_user_systems:
            try:
                require_per_user_system(self.client_manager.tapis_client, exec_system_id, identity.token)
            except PerUserSystemError as exc:
                log.error("(%s) %s", job_wrapper.job_id, exc)
                job_wrapper.fail(PER_USER_SYSTEM_FAILURE)
                return
            self._per_user_systems.add(exec_system_id)
        if not job.job_runner_external_id and self._adopt_unrecorded_job(job_wrapper, identity):
            return
        # PulsarJobRunner builds its client through get_client_from_wrapper, which would
        # resolve (and with OIDC, refresh) the token a second time.
        self._queueing_identities[job_wrapper.job_id] = identity
        try:
            super().queue_job(job_wrapper)
        finally:
            self._queueing_identities.pop(job_wrapper.job_id, None)

    def _queue_fail_job(self, job_wrapper: "MinimalJobWrapper", message: str) -> None:
        # As PulsarJobRunner fails a job it couldn't prepare: fail_job keeps the job's own
        # destination, so its resubmit rules still apply.
        job_state = self._job_state(job_wrapper.get_job(), job_wrapper)
        job_state.fail_message = message
        self.work_queue.put((self.fail_job, job_state))

    def _adopt_unrecorded_job(self, job_wrapper: "MinimalJobWrapper", identity: TapisIdentity) -> bool:
        """Watch the Tapis job an earlier attempt to queue this one submitted but never recorded.

        A handler that stops between submitting and recording the uuid requeues the job;
        submitting again would run it twice. True when the job needs nothing more from queue_job.
        """
        job = job_wrapper.get_job()
        try:
            client = self.get_identified_client(
                self._wrapper_params(job_wrapper), job_wrapper.job_id, identity=identity
            )
        except ValueError:
            # A misconfigured destination; PulsarJobRunner fails the job for it.
            return False
        try:
            uuid = client.find_unrecorded_job()
        except AmbiguousSubmission as exc:
            log.error("(%s) Not resubmitting: %s", job_wrapper.job_id, exc)
            job_wrapper.fail(
                f"More than one Tapis job ({', '.join(exc.uuids)}) is running for this job, so it was not "
                "resubmitted. Please contact the Galaxy administrator."
            )
            return True
        except Exception:
            log.exception("(%s) Could not check Tapis for an earlier submission", job_wrapper.job_id)
            job_wrapper.fail(
                "An earlier submission of this job may have reached Tapis, and Galaxy could not confirm "
                "either way, so it was not resubmitted. Retry once Tapis is reachable."
            )
            return True
        if uuid is None:
            return False
        log.warning("(%s) Adopting Tapis job %s instead of resubmitting", job_wrapper.job_id, uuid)
        # The job wasn't prepared again, so it stands where recover() would leave it.
        job_wrapper.command_line = job.get_command_line()
        job_destination = job_wrapper.job_destination
        # As queue_job would have before recording the uuid, so the stored destination matches.
        self._populate_parameter_defaults(job_destination)
        job_wrapper.set_job_destination(job_destination, external_id=uuid, flush=True, job=job)
        job_state = AsynchronousJobState(job_wrapper=job_wrapper, job_destination=job_destination, job_id=uuid)
        job_state.old_state = model.Job.states.NEW
        job_state.running = False
        self.monitor_job(job_state)
        return True

    def _find_container(
        self,
        job_wrapper: "MinimalJobWrapper",
        compute_working_directory: str | None = None,
        compute_tool_directory: str | None = None,
        compute_job_directory: str | None = None,
        compute_tmp_directory: str | None = None,
        compute_environment: "ComputeEnvironment | None" = None,
    ) -> Container | None:
        container: Container | None = super()._find_container(
            job_wrapper,
            compute_working_directory=compute_working_directory,
            compute_tool_directory=compute_tool_directory,
            compute_job_directory=compute_job_directory,
            compute_tmp_directory=compute_tmp_directory,
            compute_environment=compute_environment,
        )
        # With remote container handling, launch() refuses the job with a message naming the setting.
        if container is None or asbool(job_wrapper.job_destination.params.get("remote_container_handling")):
            return container
        # PulsarJobRunner fails the job with these messages, so the user sees them.
        image = unreachable_container_image(container, compute_job_directory, compute_environment)
        if image:
            raise ContainerRequiredException(f"the container image path doesn't exist on the execution system: {image}")
        binds = unreachable_container_binds(container, compute_job_directory)
        if binds:
            raise ContainerRequiredException(
                "container binds reference paths that don't exist on the execution system: " + ", ".join(binds)
            )
        return container

    def _client_params(self, job_destination_params: dict[str, Any]) -> dict[str, Any]:
        params = dict(job_destination_params.items())
        for runner_key, client_key in _CLIENT_DEFAULTS.items():
            value = self.tapis_params[runner_key]
            if value and not params.get(client_key):
                params[client_key] = value
        return params

    def get_client(
        self,
        job_destination_params: dict[str, Any],
        job_id: int | str,
        env: list[Any] | None = None,
        external_id: str | None = None,
    ) -> TapisPulsarJobClient:
        # PulsarJobRunner's own callers of this are all overridden here.
        raise ValueError("A Tapis Pulsar client needs the job owner's Tapis identity; use get_identified_client")

    def get_identified_client(
        self,
        job_destination_params: dict[str, Any],
        job_id: int | str,
        *,
        identity: TapisIdentity,
        env: list[Any] | None = None,
        external_id: str | None = None,
    ) -> TapisPulsarJobClient:
        # No job files or token endpoints: they carry Galaxy job keys, and everything moves through Tapis.
        get_client_kwds: dict[str, Any] = dict(identity=identity, env=env or [])
        if external_id:
            get_client_kwds["external_id"] = str(external_id)
        client_manager: TapisPulsarClientManager = self.client_manager
        return client_manager.get_client(self._client_params(job_destination_params), str(job_id), **get_client_kwds)

    @staticmethod
    def _wrapper_params(job_wrapper: "MinimalJobWrapper") -> dict[str, Any]:
        job = job_wrapper.get_job()
        params = job_wrapper.job_destination.params.copy()
        params["resubmission_count"] = job.resubmission_count
        if user := job.user:
            for key, value in params.items():
                if value and isinstance(value, str):
                    params[key] = model.User.expand_user_properties(user, value)
        return params

    def get_client_from_wrapper(self, job_wrapper: "MinimalJobWrapper") -> TapisPulsarJobClient:
        # PulsarJobRunner's body, repeated because it calls get_client with no way to pass the identity.
        env = job_wrapper.job_destination.env.copy()
        identity = self._queueing_identities.get(job_wrapper.job_id) or self._tapis_identity(job_wrapper.get_job())
        return self.get_identified_client(
            self._wrapper_params(job_wrapper), job_wrapper.job_id, env=env, identity=identity
        )

    def get_client_from_state(self, job_state: AsynchronousJobState) -> TapisPulsarJobClient:
        job_wrapper = job_state.job_wrapper
        job = job_wrapper.get_job()
        finishing = self._finishing_clients.get(job_wrapper.job_id)
        if finishing is not None and finishing.external_id == job.get_job_runner_external_id():
            return finishing
        try:
            identity = self._tapis_identity(job)
        except (TapisTokenError, TapisTransientError) as exc:
            if isinstance(exc, TapisTokenError):
                self._token_errors.setdefault(job_wrapper.job_id, (self._clock(), token_error_message(exc)))
            # Polling treats anything but a transport error as the job being over; a
            # token refresh or scratch lookup can recover, so keep watching instead.
            raise PulsarClientTransportError(transport_message=str(exc)) from None
        except SQLAlchemyError as exc:
            # OIDC tokens come from the user's social_auth rows; a database blip passes too.
            raise PulsarClientTransportError(transport_message=f"database error: {type(exc).__name__}") from None
        self._token_errors.pop(job_wrapper.job_id, None)
        try:
            return self.get_identified_client(
                job_state.job_destination.params,
                job_wrapper.job_id,
                external_id=job.get_job_runner_external_id(),
                identity=identity,
            )
        except ValueError:
            # Polling finishes the job on this silently, so say why here.
            log.exception("(%s) Tapis Pulsar destination is misconfigured", job_wrapper.job_id)
            raise

    def check_watched_item_state(self, job_state: AsynchronousJobState) -> AsynchronousJobState | None:
        # Every check is a Tapis Jobs API call as the user, so space them out per job.
        job_id = job_state.job_wrapper.job_id
        now = self._clock()
        if now < self._next_status_poll.get(job_id, now):
            return job_state
        next_poll = self._next_status_poll[job_id] = now + self.tapis_params["tapis_status_poll_interval"]
        result = super().check_watched_item_state(job_state)
        if result is not None and self._token_grace_is_over(job_state):
            result = None
        if result is None:
            self._token_errors.pop(job_id, None)
            # finish_job may already have put the job back to watch, with its own next poll.
            if self._next_status_poll.get(job_id) == next_poll:
                self._next_status_poll.pop(job_id, None)
        return result

    def _token_grace_is_over(self, job_state: AsynchronousJobState) -> bool:
        """Fail a job whose owner has had no usable token for too long; the Tapis job may still run."""
        token_error = self._token_errors.get(job_state.job_wrapper.job_id)
        if token_error is None:
            return False
        since, message = token_error
        elapsed = self._clock() - since
        if elapsed < self.tapis_params["tapis_token_error_grace"]:
            return False
        log.error("(%s) No usable Tapis token for this job's owner for %.0f seconds", job_state.job_id, elapsed)
        self.fail_job(job_state, message=message)
        return True

    def finish_job(self, job_state: JobState) -> None:
        assert isinstance(job_state, AsynchronousJobState)
        job_id = job_state.job_wrapper.job_id
        try:
            client = self.get_client_from_state(job_state)
            client.full_status()
        except PulsarClientTransportError as exc:
            # PulsarJobRunner fails the job for any error here, though the Tapis job is over
            # and may well have succeeded; watch it again and finish on a later poll.
            log.error("(%s) Communication error with Tapis finishing job, will retry: %s", job_id, exc)
            self._next_status_poll[job_id] = self._clock() + self.tapis_params["tapis_status_poll_interval"]
            self.monitor_job(job_state)
            return
        except Exception:
            # PulsarJobRunner's finish_job runs into the same error and fails the job for it.
            super().finish_job(job_state)
            return
        # The client caches the final status, so Pulsar's finish path makes no second read.
        self._finishing_clients[job_id] = client
        try:
            super().finish_job(job_state)
        finally:
            self._finishing_clients.pop(job_id, None)

    def _update_job_state_for_status(
        self,
        job_state: AsynchronousJobState,
        pulsar_status: str | None,
        full_status: dict[str, Any] | None = None,
    ) -> AsynchronousJobState | None:
        # A stopped job is cancelled outside the poll's try, and anything raised there
        # stops the monitor checking every job after this one.
        try:
            return super()._update_job_state_for_status(job_state, pulsar_status, full_status=full_status)
        except PulsarClientTransportError as exc:
            log.error("(%s) Communication error with Tapis stopping job, will retry: %s", job_state.job_id, exc)
            return job_state
        except TapisApiError as exc:
            if pulsar_status in _ENDED_STATUSES:
                log.warning("(%s) Tapis would not cancel stopped job, already over: %s", job_state.job_id, exc)
                self.mark_as_finished(job_state)
                return None
            # The Tapis job may still be running; the next poll sees it end or cancels again.
            log.error("(%s) Tapis would not cancel stopped job, will retry: %s", job_state.job_id, exc)
            return job_state

    def stop_job(self, job_wrapper: "MinimalJobWrapper") -> None:
        job = job_wrapper.get_job()
        external_id = job.job_runner_external_id
        if not external_id:
            return
        if job.get_external_output_metadata():
            # The Tapis job is over; Galaxy's metadata step is local and records no PID to stop.
            return
        if self._cancel_tapis_job(job_wrapper, external_id):
            # A deleted job isn't polled into the STOPPED branch's cancel, so nothing else
            # would ask again, and the Tapis job would run out its allocation.
            now = self._clock()
            retry_at = now + self.tapis_params["tapis_status_poll_interval"]
            with self._pending_cancels_lock:
                self._pending_cancels.setdefault(external_id, (job_wrapper, retry_at, now + CANCEL_RETRY_WINDOW))

    def _cancel_tapis_job(self, job_wrapper: "MinimalJobWrapper", external_id: str) -> bool:
        """Ask Tapis to cancel a job; True when Tapis or a token was unavailable and it's worth retrying."""
        job = job_wrapper.get_job()
        try:
            client = self.get_identified_client(
                job.destination_params or {}, job.id, external_id=external_id, identity=self._tapis_identity(job)
            )
            client.kill()
        except (PulsarClientTransportError, TapisTransientError, TapisTokenError) as exc:
            log.error("(%s) Could not cancel Tapis job %s, will retry: %s", job.id, external_id, exc)
            return True
        except Exception:
            # fail_job stops a job before failing it, and that is often one Tapis already ended.
            log.warning("(%s) Could not cancel Tapis job %s", job.id, external_id, exc_info=True)
        return False

    def check_watched_items(self) -> None:
        self._retry_pending_cancels()
        super().check_watched_items()

    def _retry_pending_cancels(self) -> None:
        # Inline on the monitor thread: one Tapis call per due cancel, at most once a poll interval.
        now = self._clock()
        with self._pending_cancels_lock:
            due = [(uuid, entry) for uuid, entry in self._pending_cancels.items() if entry[1] <= now]
        for uuid, (job_wrapper, _, give_up_at) in due:
            if now >= give_up_at:
                log.error("(%s) Still could not cancel Tapis job %s, giving up", job_wrapper.job_id, uuid)
                retry = False
            else:
                try:
                    retry = self._cancel_tapis_job(job_wrapper, uuid)
                except Exception:
                    # Every watched job is polled after this, so nothing here may escape.
                    log.exception("(%s) Retrying the cancel of Tapis job %s failed", job_wrapper.job_id, uuid)
                    retry = True
            with self._pending_cancels_lock:
                if retry:
                    retry_at = now + self.tapis_params["tapis_status_poll_interval"]
                    self._pending_cancels[uuid] = (job_wrapper, retry_at, give_up_at)
                else:
                    self._pending_cancels.pop(uuid, None)
