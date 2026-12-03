"""A Pulsar client whose transport is Tapis instead of HTTP or a message queue.

Pulsar's own client code still decides what to stage and rewrites paths; each
transport call lands on the Tapis Files and Jobs APIs, made as the end user.
The far side is ``pulsar-submit`` run by a Tapis batch job (see ``pulsar_remote``).
"""

import functools
import json
import logging
import os
import posixpath
from collections.abc import Callable
from dataclasses import (
    dataclass,
    field,
)
from typing import (
    Any,
    ParamSpec,
    Protocol,
    TypeVar,
)

import yaml
from pulsar.client.client import BaseRemoteConfiguredJobClient
from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.util import ExternalId

from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.pulsar_remote import (
    APP_CONFIG_FILE,
    CONTROL_DIR,
    FULL_STATUS_FILE,
    LAUNCH_FILE,
    render_app_config,
    render_wrapper,
    STATUS_SCRIPT_FILE,
    WRAPPER_ERROR_FILE,
    WRAPPER_FILE,
)
from galaxy.jobs.runners.util.tapis.reconcile import (
    attempt_tag,
    job_tag,
)
from galaxy.jobs.runners.util.tapis.request_params import (
    int_or_none,
    normalize_scheduler_options,
    WRAPPER_APP_ARG_NAME,
)
from galaxy.jobs.runners.util.tapis.states import (
    is_terminal,
    TapisJobStatus,
)

log = logging.getLogger(__name__)

# Read by path rather than imported: it imports pulsar.main, which Galaxy doesn't need.
STATUS_SCRIPT_PATH = os.path.join(os.path.dirname(__file__), "pulsar_full_status.py")

DEFAULT_MANAGER = "_default_"
# The app config's own values win over these so each job keeps its own persistence.
_PROTECTED_APP_CONFIG_KEYS = ("staging_directory", "persistence_directory")
_RESOURCE_KEYS = ("maxMinutes", "nodeCount", "coresPerNode", "memoryMB")
# Always sent: the generic app defaults to FORK, which runs the job on the login node.
DEFAULT_JOB_TYPE = "BATCH"
_JOB_TYPES = ("BATCH", "FORK")

_PULSAR_STATUS = {
    TapisJobStatus.PENDING: "queued",
    TapisJobStatus.PROCESSING_INPUTS: "queued",
    TapisJobStatus.STAGING_INPUTS: "queued",
    TapisJobStatus.STAGING_JOB: "queued",
    TapisJobStatus.SUBMITTING_JOB: "queued",
    TapisJobStatus.QUEUED: "queued",
    # Tapis can resume from these, and coerce() maps unknown statuses here too.
    TapisJobStatus.BLOCKED: "queued",
    TapisJobStatus.PAUSED: "queued",
    TapisJobStatus.RUNNING: "running",
    TapisJobStatus.ARCHIVING: "running",
    TapisJobStatus.FINISHED: "complete",
    TapisJobStatus.FAILED: "failed",
    TapisJobStatus.CANCELLED: "cancelled",
}
# Tapis only knows whether the wrapper exited zero; Pulsar's verdict is in the status file.
_RECONCILED = frozenset({TapisJobStatus.FINISHED, TapisJobStatus.FAILED})

OTHER_ATTEMPT_REASON = "status file is from another attempt"
UNREADABLE_REASON = "unreadable status file"

_P = ParamSpec("_P")
_R = TypeVar("_R")


class TapisTransport(Protocol):
    """The Tapis calls this client makes; ``TapisClient`` and the local test client both provide them."""

    def files_mkdir(self, system_id: str, path: str, *, token: str) -> None: ...

    def files_upload(self, system_id: str, path: str, content: bytes, *, token: str) -> None: ...

    def files_upload_from(self, system_id: str, path: str, local_path: str, *, token: str) -> None: ...

    def files_download(self, system_id: str, path: str, *, token: str) -> bytes: ...

    def files_download_to(self, system_id: str, path: str, local_path: str, *, token: str) -> None: ...

    def files_delete(self, system_id: str, path: str, *, token: str) -> None: ...

    def submit_job(self, request: dict[str, Any], *, token: str) -> dict[str, Any]: ...

    def get_status(self, uuid: str, *, token: str) -> dict[str, Any]: ...

    def get_job(self, uuid: str, *, token: str) -> dict[str, Any]: ...

    def cancel_job(self, uuid: str, *, token: str) -> None: ...

    def get_system(self, system_id: str, *, token: str) -> dict[str, Any]: ...

    def search_jobs_by_tag(self, tag: str, *, token: str) -> list[dict[str, Any]]: ...


class AmbiguousSubmission(Exception):
    """More than one live Tapis job claims to be this attempt; adopting either would orphan the other."""

    def __init__(self, uuids: list[str]) -> None:
        self.uuids = uuids
        super().__init__(f"live Tapis jobs {', '.join(uuids)} were all launched for this job")


class PulsarOutputNotFound(Exception):
    """A declared output isn't on the execution system.

    Deliberately neither ``OSError`` nor a transport error: Pulsar's finish_job treats
    those as infrastructure failures, but a missing work-directory output is tolerated.
    """


class PulsarOutputFetchError(OSError):
    """Tapis refused or failed to send a declared output for some reason other than its absence.

    An ``OSError`` (but not ``FileNotFoundError``) so Pulsar's collector fails the job
    rather than treating a work-directory output as one the tool never wrote.
    """


def tapis_to_pulsar_status(status: TapisJobStatus) -> str:
    return _PULSAR_STATUS[status]


def _transport_errors(method: Callable[_P, _R]) -> Callable[_P, _R]:
    """Turn a Tapis failure that may clear on its own into the error Galaxy keeps watching through."""

    @functools.wraps(method)
    def wrapper(*args: _P.args, **kwds: _P.kwargs) -> _R:
        try:
            return method(*args, **kwds)
        except TapisTransientError as exc:
            raise PulsarClientTransportError(transport_code=exc.status, transport_message=exc.message) from exc

    return wrapper


@dataclass(frozen=True)
class TapisIdentity:
    """Who a job runs as on the execution system; built per call and never persisted."""

    username: str
    token: str = field(repr=False)
    jobs_directory: str


def archive_settings(exec_system_id: str, control_dir: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Archive fields for the submit request, plus the ``parameterSet.archiveFilter`` if one is needed."""
    # Tapis skips the archive transfer when the archive location is the exec output dir
    # itself. If a live job shows otherwise, archive to f"{control_dir}/archive" with
    # {"includes": [FULL_STATUS_FILE]} instead.
    return {"archiveSystemId": exec_system_id, "archiveSystemDir": control_dir, "archiveOnAppError": True}, None


def merge_app_config(rendered: dict[str, Any], caller: dict[str, Any] | None) -> dict[str, Any]:
    """Overlay a destination's ``pulsar_app_config`` on the rendered per-job app config.

    Caller options for the default manager (as ``manager`` or ``managers._default_``)
    merge into the rendered one, whose own settings win; other managers are dropped.
    """
    app_config = dict(caller or {})
    manager_options = dict(app_config.pop("manager", None) or {})
    caller_managers = dict(app_config.pop("managers", None) or {})
    manager_options.update(caller_managers.pop(DEFAULT_MANAGER, None) or {})
    if caller_managers:
        # pulsar-submit only drives the default manager; others would just be built and idle.
        log.warning("Ignoring pulsar_app_config managers other than %s: %s", DEFAULT_MANAGER, sorted(caller_managers))
    # Manager-level directories would override the per-job app-level ones.
    for key in _PROTECTED_APP_CONFIG_KEYS:
        manager_options.pop(key, None)
    for key, value in rendered.items():
        if key == "managers":
            continue
        if key in _PROTECTED_APP_CONFIG_KEYS:
            app_config[key] = value
        else:
            app_config.setdefault(key, value)
    app_config["managers"] = {DEFAULT_MANAGER: {**manager_options, **rendered["managers"][DEFAULT_MANAGER]}}
    return app_config


class TapisPulsarJobClient(BaseRemoteConfiguredJobClient):  # type: ignore[misc]  # pulsar is untyped
    def __init__(
        self,
        destination_params: dict[str, Any],
        job_id: str,
        client_manager: "TapisPulsarClientManager",
        identity: TapisIdentity,
    ) -> None:
        super().__init__(destination_params, job_id, client_manager)
        self._identity = identity
        self._tapis: TapisTransport = client_manager.tapis_client
        self._wrapper_pythonpath = client_manager.wrapper_pythonpath
        params = self.destination_params
        self.exec_system_id: str = params.get("exec_system_id") or ""
        if not self.exec_system_id:
            raise ValueError("Tapis Pulsar destination requires 'exec_system_id'")
        self.app_id: str | None = params.get("app_id")
        self.app_version: str | None = params.get("app_version")
        self.pulsar_venv: str | None = params.get("pulsar_venv")
        self.tapis_job_params: dict[str, Any] = dict(params.get("tapis_job_params") or {})
        self.job_type = self.tapis_job_params.get("jobType", DEFAULT_JOB_TYPE)
        if self.job_type not in _JOB_TYPES:
            raise ValueError(f"tapis_job_params jobType must be one of {', '.join(_JOB_TYPES)}, got {self.job_type!r}")
        self._made_directories: set[str] = set()
        self._full_status: dict[str, Any] | None = None
        self._clean_succeeded = False

    def default_staging_directory(self, destination_params: dict[str, Any]) -> None:
        # The identity's jobs_directory (set by the manager) is the only staging location.
        return None

    @property
    def _job_dir(self) -> str:
        return str(self.job_directory.path)

    @property
    def _control_dir(self) -> str:
        return posixpath.join(self._job_dir, CONTROL_DIR)

    def _ensure_directory(self, path: str) -> None:
        if path not in self._made_directories:
            if path == self._job_dir:
                self._clean_previous_attempt()
            self._tapis.files_mkdir(self.exec_system_id, path, token=self._identity.token)
            self._made_directories.add(path)

    @property
    def _resubmission_count(self) -> int:
        return int_or_none(self.destination_params.get("resubmission_count")) or 0

    @property
    def _submit_tags(self) -> list[str]:
        # The attempt tag keeps a resubmission from adopting the attempt before it, which
        # shares this directory and may still be ending.
        return [job_tag(self.job_id), attempt_tag(self._resubmission_count)]

    def _clean_previous_attempt(self) -> None:
        """Empty the job directory before the first file is staged into it.

        Galaxy's own clean() before a resubmission swallows errors, and a first attempt
        gets none, yet the directory is keyed by Galaxy job id alone: a reset Galaxy
        database reuses ids. Pulsar ignores a launch into a directory that already holds
        a final status, so stale state must not survive. Orphan adoption reads the
        launch file earlier, on a client of its own.
        """
        if not self._clean_succeeded:
            self.clean()

    @_transport_errors
    def put_file(
        self,
        path: str,
        input_type: str,
        name: str | None = None,
        contents: str | bytes | None = None,
        action_type: str = "transfer",
    ) -> dict[str, str]:
        # action_type is ignored: on this transport every staged file goes through the Tapis Files API.
        remote = self.job_directory.calculate_path(name or os.path.basename(path), input_type)
        self._ensure_directory(self._job_dir)
        # As the native stager does: don't count on a Files upload creating its parent.
        self._ensure_directory(posixpath.dirname(remote))
        token = self._identity.token
        if contents is not None:
            if isinstance(contents, str):
                contents = contents.encode("utf-8")
            self._tapis.files_upload(self.exec_system_id, remote, contents, token=token)
        else:
            self._tapis.files_upload_from(self.exec_system_id, remote, path, token=token)
        return {"path": remote}

    @_transport_errors
    def launch(
        self,
        command_line: str,
        dependencies_description: Any = None,
        env: list[dict[str, Any]] | None = None,
        remote_staging: dict[str, Any] | None = None,
        job_config: dict[str, Any] | None = None,
        dynamic_file_sources: Any = None,
        container_info: dict[str, Any] | None = None,
        token_endpoint: str | None = None,
        pulsar_app_config: dict[str, Any] | None = None,
    ) -> ExternalId:
        if container_info is not None:
            raise ValueError(
                "Tapis Pulsar destinations build the container command in Galaxy; "
                "set remote_container_handling: false"
            )
        missing = [key for key in ("app_id", "app_version", "pulsar_venv") if not getattr(self, key)]
        if missing:
            raise ValueError(f"Tapis Pulsar destination is missing: {', '.join(missing)}")

        # The OIDC token endpoint carries a Galaxy job key, which must never reach the execution system.
        message = self._build_setup_message(
            command_line,
            dependencies_description=dependencies_description,
            env=env,
            remote_staging=remote_staging,
            job_config=job_config,
            dynamic_file_sources=dynamic_file_sources,
            token_endpoint=None,
        )
        # Galaxy already discarded the previous attempt; a resubmission count here makes the
        # far side delete the directory we just staged into.
        message.pop("resubmission_count", None)
        if job_config and "touch_outputs" in job_config:
            message["touch_outputs"] = job_config["touch_outputs"]

        app_config = merge_app_config(
            render_app_config(self._identity.jobs_directory, self._job_dir), pulsar_app_config
        )

        control_dir = self._control_dir
        wrapper_path = posixpath.join(control_dir, WRAPPER_FILE)
        assert self.pulsar_venv
        wrapper = render_wrapper(
            job_directory=self._job_dir,
            pulsar_venv=self.pulsar_venv,
            job_id=str(self.job_id),
            pythonpath=self._wrapper_pythonpath,
        )
        token = self._identity.token
        self._ensure_directory(self._job_dir)
        self._ensure_directory(control_dir)
        uploads = {
            LAUNCH_FILE: json.dumps(message).encode("utf-8"),
            APP_CONFIG_FILE: yaml.safe_dump(app_config).encode("utf-8"),
            WRAPPER_FILE: wrapper.encode("utf-8"),
        }
        for name, content in uploads.items():
            self._tapis.files_upload(self.exec_system_id, posixpath.join(control_dir, name), content, token=token)
        self._tapis.files_upload_from(
            self.exec_system_id, posixpath.join(control_dir, STATUS_SCRIPT_FILE), STATUS_SCRIPT_PATH, token=token
        )

        try:
            response = self._tapis.submit_job(self._submit_request(control_dir, wrapper_path), token=token)
        except TapisTransientError as exc:
            accepted = self._submission_that_got_through()
            if accepted is None:
                raise exc
            log.warning("Submitting Pulsar job %s failed (%s), but Tapis has job %s for it", self.job_id, exc, accepted)
            return ExternalId(accepted)
        uuid = response.get("uuid") if isinstance(response, dict) else None
        if not uuid:
            raise TapisApiError(0, f"Tapis job submission for Galaxy job {self.job_id} returned no job uuid")
        uuid = str(uuid)
        log.info("Submitted Tapis job %s for Pulsar job %s", uuid, self.job_id)
        return ExternalId(uuid)

    @_transport_errors
    def fetch_output(
        self, path: str, name: str | None, working_directory: str, action_type: str, output_type: str
    ) -> None:
        # name is None for primary outputs; extra files arrive one call each, with no listing.
        name = name or os.path.basename(path)
        if posixpath.isabs(name) or posixpath.normpath(name).split("/")[0] == "..":
            raise ValueError(f"Refusing to fetch output {name!r}: it is outside its directory")
        remote = self.job_directory.calculate_path(name, output_type)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            self._tapis.files_download_to(self.exec_system_id, remote, path, token=self._identity.token)
        except TapisTransientError:
            raise
        except TapisApiError as exc:
            if exc.status == 404:
                raise PulsarOutputNotFound(f"Output {name!r} is not in the Pulsar job directory") from exc
            raise PulsarOutputFetchError(f"Could not download output {name!r}: {exc}") from exc

    @_transport_errors
    def find_unrecorded_job(self) -> str | None:
        """A live Tapis job this attempt already launched from its directory, when Galaxy never recorded its id.

        Raises :class:`AmbiguousSubmission` when more than one qualifies.
        """
        # launch() writes this before it submits, so without it nothing was submitted.
        if self._download_control_file(LAUNCH_FILE) is None:
            return None
        live = self._live_jobs_for_this_attempt()
        if len(live) > 1:
            raise AmbiguousSubmission(live)
        return live[0] if live else None

    def _submission_that_got_through(self) -> str | None:
        """The Tapis job a submission whose response was lost created, if it can be found.

        Best effort: Tapis may not have indexed the new job's tags yet, and one that
        already ended isn't live, so a miss still fails the Galaxy job as before.
        """
        try:
            live = self._live_jobs_for_this_attempt()
        except Exception as exc:
            log.warning("Could not check Tapis for a submission of Pulsar job %s: %s", self.job_id, exc)
            return None
        if len(live) > 1:
            log.error("Tapis jobs %s were all launched for Pulsar job %s", ", ".join(live), self.job_id)
            return None
        return live[0] if live else None

    def _live_jobs_for_this_attempt(self) -> list[str]:
        token = self._identity.token
        wanted_tags = set(self._submit_tags)
        live: list[str] = []
        for record in self._tapis.search_jobs_by_tag(job_tag(self.job_id), token=token) or []:
            uuid = record.get("uuid") if isinstance(record, dict) else None
            if not uuid or str(uuid) in live:
                continue
            # Search results are summaries, and how Tapis matches a tag isn't pinned down;
            # the full record says which attempt and directory a job belongs to.
            job = self._tapis.get_job(str(uuid), token=token)
            if is_terminal(TapisJobStatus.coerce(str(job.get("status")))):
                continue
            exec_dir = job.get("execSystemExecDir")
            if wanted_tags.issubset(job.get("tags") or []) and (
                exec_dir and posixpath.normpath(str(exec_dir)) == posixpath.normpath(self._control_dir)
            ):
                live.append(str(uuid))
            else:
                # Running, tagged for this Galaxy job, but not this attempt's: left alone, and
                # this job is submitted again, so someone may need to look at it.
                log.warning(
                    "Live Tapis job %s is tagged for Galaxy job %s but not adopted (tags %s, exec dir %s)",
                    uuid,
                    self.job_id,
                    job.get("tags"),
                    exec_dir,
                )
        return live

    @_transport_errors
    def kill(self) -> None:
        if not self.external_id:
            return
        self._tapis.cancel_job(self._tapis_job_uuid, token=self._identity.token)

    @_transport_errors
    def clean(self) -> None:
        self._tapis.files_delete(self.exec_system_id, self._job_dir, token=self._identity.token)
        self._clean_succeeded = True

    @_transport_errors
    def get_status(self) -> str:
        tapis_status = self._tapis_status()
        if tapis_status not in _RECONCILED:
            return tapis_to_pulsar_status(tapis_status)
        return self._reconcile(tapis_status)[0]

    @_transport_errors
    def full_status(self) -> dict[str, Any]:
        # Galaxy builds a new client per poll and for finish_job, so this cache only spares
        # the full_status() call that follows a "failed" get_status() on the same client.
        if self._full_status is not None:
            return self._full_status
        return self._reconcile(self._tapis_status())[1]

    @property
    def _tapis_job_uuid(self) -> str:
        if not self.external_id:
            raise ValueError(f"Galaxy job {self.job_id} has no Tapis job id")
        return str(self.external_id)

    def _tapis_status(self) -> TapisJobStatus:
        response = self._tapis.get_status(self._tapis_job_uuid, token=self._identity.token)
        raw = response.get("status") if isinstance(response, dict) else None
        status = TapisJobStatus.coerce(str(raw))
        if status.value != raw:
            log.warning("Unknown Tapis status %r for Tapis job %s, treating it as BLOCKED", raw, self._tapis_job_uuid)
        return status

    def _reconcile(self, tapis_status: TapisJobStatus) -> tuple[str, dict[str, Any]]:
        """Combine the Tapis job state with the far side's status file into Pulsar's status and full status."""
        status = "failed"
        body = self._download_control_file(FULL_STATUS_FILE)
        if body is None:
            full_status = self._synthesized_failure(*self._missing_status_reason(tapis_status))
        else:
            try:
                parsed = json.loads(body.decode("utf-8"))
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                full_status = self._synthesized_failure(UNREADABLE_REASON)
            elif parsed.get("tapis_job_uuid") != self._tapis_job_uuid:
                # A resubmission reuses the job directory; an older attempt's verdict must not count.
                full_status = self._synthesized_failure(OTHER_ATTEMPT_REASON + self._last_message_suffix())
            elif tapis_status == TapisJobStatus.FINISHED and parsed.get("status") == "complete":
                status = "complete"
                full_status = parsed
            elif tapis_status in _RECONCILED and not parsed.get("runner_state_message"):
                full_status = self._explained_failure(tapis_status, parsed)
            else:
                full_status = parsed
        if is_terminal(tapis_status):
            self._full_status = full_status
        return status, full_status

    def _download_control_file(self, name: str) -> bytes | None:
        """Read a file from the job's control directory, ``None`` if it isn't there."""
        path = posixpath.join(self._control_dir, name)
        try:
            return self._tapis.files_download(self.exec_system_id, path, token=self._identity.token)
        except TapisTransientError:
            raise
        except TapisApiError as exc:
            if exc.status == 404:
                return None
            raise

    def _missing_status_reason(self, tapis_status: TapisJobStatus) -> tuple[str, str | None]:
        """A one-line reason and, when the wrapper left one, its error output."""
        reason = f"Tapis job {tapis_status.value} without a Pulsar status file"
        wrapper_error = self._download_control_file(WRAPPER_ERROR_FILE)
        if wrapper_error and wrapper_error.strip():
            return f"{reason}; see stderr for the wrapper output", wrapper_error.decode("utf-8", errors="replace")
        return reason + self._last_message_suffix(), None

    def _explained_failure(self, tapis_status: TapisJobStatus, parsed: dict[str, Any]) -> dict[str, Any]:
        """This attempt's own status file, plus why it doesn't count as success.

        Galaxy otherwise shows only its generic remote-error message; a far side that
        stopped short (a truncated launch file leaves Pulsar at preprocessing) has its
        story in the wrapper output instead.
        """
        reason = f"Tapis job {tapis_status.value} with Pulsar status {parsed.get('status')!r}"
        detail = None
        wrapper_error = self._download_control_file(WRAPPER_ERROR_FILE)
        if wrapper_error and wrapper_error.strip():
            reason += "; see stderr for the wrapper output"
            detail = wrapper_error.decode("utf-8", errors="replace")
        else:
            reason += self._last_message_suffix()
        stderr = parsed.get("stderr") or ""
        return {
            **parsed,
            "runner_state_message": reason,
            "stderr": "\n".join(part for part in (stderr, reason, detail) if part),
        }

    def _last_message_suffix(self) -> str:
        job = self._tapis.get_job(self._tapis_job_uuid, token=self._identity.token)
        last_message = job.get("lastMessage") if isinstance(job, dict) else None
        return f"; Tapis reported: {last_message}" if last_message else ""

    def _synthesized_failure(self, reason: str, detail: str | None = None) -> dict[str, Any]:
        return {
            "complete": "true",
            "status": "failed",
            # Not None: Galaxy's finish path treats a missing exit code as success, and a
            # job cancelled outside Galaxy reaches finish_job with this dict.
            "returncode": 1,
            "stdout": "",
            "stderr": f"{reason}\n{detail}" if detail else reason,
            # Galaxy shows this as the job's message, which it trims to 255 characters.
            "runner_state_message": reason,
            "job_id": str(self.job_id),
            # Pulsar's output collection needs this listing (a job cancelled outside Galaxy
            # reaches finish_job); empty means fetch nothing. The other listings stay unset
            # because Galaxy reads metadata_directory_contents as "the far side reported its files".
            "outputs_directory_contents": [],
        }

    def _submit_request(self, control_dir: str, wrapper_path: str) -> dict[str, Any]:
        archive_fields, archive_filter = archive_settings(self.exec_system_id, control_dir)
        parameter_set: dict[str, Any] = {"appArgs": [{"name": WRAPPER_APP_ARG_NAME, "arg": wrapper_path}]}
        scheduler_options = normalize_scheduler_options(self.tapis_job_params.get("schedulerOptions"))
        if scheduler_options:
            parameter_set["schedulerOptions"] = scheduler_options
        if archive_filter:
            parameter_set["archiveFilter"] = archive_filter
        request: dict[str, Any] = {
            "name": f"galaxy-pulsar-{self.job_id}",
            "appId": self.app_id,
            "appVersion": self.app_version,
            "jobType": self.job_type,
            "execSystemId": self.exec_system_id,
            # All three in the job's own control dir, so Tapis writes nothing outside it.
            "execSystemExecDir": control_dir,
            "execSystemInputDir": control_dir,
            "execSystemOutputDir": control_dir,
            **archive_fields,
            "parameterSet": parameter_set,
            "tags": self._submit_tags,
        }
        queue = self.tapis_job_params.get("execSystemLogicalQueue") or self.tapis_job_params.get("queue")
        if queue:
            request["execSystemLogicalQueue"] = queue
        for key in _RESOURCE_KEYS:
            value = int_or_none(self.tapis_job_params.get(key))
            if value is not None:
                request[key] = value
        return request


class TapisPulsarClientManager:
    manager_name = DEFAULT_MANAGER

    def __init__(self, tapis_client: TapisTransport, *, wrapper_pythonpath: str | None = None) -> None:
        self.tapis_client = tapis_client
        # Only for the local client: LS6's Pulsar venv has its own galaxy-util.
        self.wrapper_pythonpath = wrapper_pythonpath

    def get_client(
        self,
        destination_params: dict[str, Any],
        job_id: str,
        *,
        identity: TapisIdentity,
        external_id: str | None = None,
        env: list[dict[str, Any]] | None = None,
        **ignored: Any,
    ) -> TapisPulsarJobClient:
        # files_endpoint/token_endpoint arrive in ``ignored`` and carry the Galaxy job key;
        # Pulsar would otherwise put it into the launch message's action mapper.
        params = dict(destination_params)
        params.pop("files_endpoint", None)
        params.pop("token_endpoint", None)
        params["jobs_directory"] = identity.jobs_directory
        params["remote_sep"] = "/"
        if env is not None:
            params["env"] = env
        if external_id is not None:
            params["external_id"] = external_id
        return TapisPulsarJobClient(params, job_id, self, identity)

    def shutdown(self, ensure_cleanup: bool = False) -> None:
        pass
