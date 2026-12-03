"""A Pulsar client whose transport is Tapis instead of HTTP or a message queue.

Pulsar's own client code still decides what to stage and rewrites paths; each
transport call lands on the Tapis Files and Jobs APIs, made as the end user.
The far side is ``pulsar-submit`` run by a Tapis batch job (see ``pulsar_remote``).
"""

import json
import logging
import os
import posixpath
from dataclasses import (
    dataclass,
    field,
)
from typing import Any

import yaml
from pulsar.client.client import BaseRemoteConfiguredJobClient
from pulsar.client.util import ExternalId

from galaxy.jobs.runners.tapis import (
    _int_or_none,
    _normalize_scheduler_options,
    WRAPPER_APP_ARG_NAME,
)
from galaxy.jobs.runners.util.tapis.client import TapisClient
from galaxy.jobs.runners.util.tapis.pulsar_remote import (
    APP_CONFIG_FILE,
    CONTROL_DIR,
    LAUNCH_FILE,
    render_app_config,
    render_wrapper,
    STATUS_SCRIPT_FILE,
    WRAPPER_FILE,
)

log = logging.getLogger(__name__)

# Read by path rather than imported: it imports pulsar.main, which Galaxy doesn't need.
STATUS_SCRIPT_PATH = os.path.join(os.path.dirname(__file__), "pulsar_full_status.py")

# The app config's own values win over these so each job keeps its own persistence.
_PROTECTED_APP_CONFIG_KEYS = ("staging_directory", "persistence_directory")
_RESOURCE_KEYS = ("maxMinutes", "nodeCount", "coresPerNode")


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
        self._tapis: TapisClient = client_manager.tapis_client
        params = self.destination_params
        self.exec_system_id: str = params.get("exec_system_id") or ""
        if not self.exec_system_id:
            raise ValueError("Tapis Pulsar destination requires 'exec_system_id'")
        self.app_id: str | None = params.get("app_id")
        self.app_version: str | None = params.get("app_version")
        self.pulsar_venv: str | None = params.get("pulsar_venv")
        self.tapis_job_params: dict[str, Any] = dict(params.get("tapis_job_params") or {})
        self._made_directories: set[str] = set()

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
            self._tapis.files_mkdir(self.exec_system_id, path, token=self._identity.token)
            self._made_directories.add(path)

    def put_file(
        self,
        path: str,
        input_type: str,
        name: str | None = None,
        contents: str | bytes | None = None,
        action_type: str = "transfer",
    ) -> dict[str, str]:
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

        app_config = dict(pulsar_app_config or {})
        rendered = render_app_config(self._identity.jobs_directory, self._job_dir)
        for key, value in rendered.items():
            if key in _PROTECTED_APP_CONFIG_KEYS:
                app_config[key] = value
            else:
                app_config.setdefault(key, value)

        control_dir = self._control_dir
        wrapper_path = posixpath.join(control_dir, WRAPPER_FILE)
        assert self.pulsar_venv
        wrapper = render_wrapper(job_directory=self._job_dir, pulsar_venv=self.pulsar_venv, job_id=str(self.job_id))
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

        response = self._tapis.submit_job(self._submit_request(control_dir, wrapper_path), token=token)
        uuid = str(response["uuid"])
        log.info("Submitted Tapis job %s for Pulsar job %s", uuid, self.job_id)
        return ExternalId(uuid)

    def _submit_request(self, control_dir: str, wrapper_path: str) -> dict[str, Any]:
        archive_fields, archive_filter = archive_settings(self.exec_system_id, control_dir)
        parameter_set: dict[str, Any] = {"appArgs": [{"name": WRAPPER_APP_ARG_NAME, "arg": wrapper_path}]}
        scheduler_options = _normalize_scheduler_options(self.tapis_job_params.get("schedulerOptions"))
        if scheduler_options:
            parameter_set["schedulerOptions"] = scheduler_options
        if archive_filter:
            parameter_set["archiveFilter"] = archive_filter
        request: dict[str, Any] = {
            "name": f"galaxy-pulsar-{self.job_id}",
            "appId": self.app_id,
            "appVersion": self.app_version,
            "execSystemId": self.exec_system_id,
            # All three in the job's own control dir, so Tapis writes nothing outside it.
            "execSystemExecDir": control_dir,
            "execSystemInputDir": control_dir,
            "execSystemOutputDir": control_dir,
            **archive_fields,
            "parameterSet": parameter_set,
            "tags": [f"galaxy-job:{self.job_id}"],
        }
        queue = self.tapis_job_params.get("execSystemLogicalQueue") or self.tapis_job_params.get("queue")
        if queue:
            request["execSystemLogicalQueue"] = queue
        for key in _RESOURCE_KEYS:
            value = _int_or_none(self.tapis_job_params.get(key))
            if value is not None:
                request[key] = value
        return request


class TapisPulsarClientManager:
    manager_name = "_default_"

    def __init__(self, tapis_client: TapisClient) -> None:
        self.tapis_client = tapis_client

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
