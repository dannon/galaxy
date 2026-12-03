"""A Tapis client that runs everything on this machine (``tapis_client: local``).

It implements just the ``TapisClient`` calls the Pulsar-over-Tapis client makes, with
the same signatures and errors. Remote paths are local paths: they are baked into
command lines and the Pulsar app config, so mapping them would hide bugs. A
submitted job runs the far-side wrapper with bash, as a Tapis BATCH job would.
"""

import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid as uuid_module
from collections.abc import Callable
from dataclasses import (
    dataclass,
    field,
)
from typing import Any

import psutil

from galaxy.jobs.runners.util.tapis.client import TapisApiError
from galaxy.jobs.runners.util.tapis.request_params import WRAPPER_APP_ARG_NAME
from galaxy.jobs.runners.util.tapis.states import (
    is_terminal,
    TapisJobStatus,
)
from galaxy.jobs.runners.util.tapis.testing import FAKE_ACCESS_TOKEN

# What LS6 gives a job besides its own variables; nothing else leaks in from Galaxy's environment.
_INHERITED_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR")
# The wrapper calls `module`, which only exists on HPC systems.
_RUN_WITH_MODULE_STUB = 'module() { :; }; export -f module; exec bash "$0"'
JOB_OUTPUT_FILE = "tapisjob.out"


@dataclass
class _LocalJob:
    uuid: str
    status: TapisJobStatus
    exec_dir: str
    tags: list[str] = field(default_factory=list)
    last_message: str | None = None
    process: subprocess.Popen[bytes] | None = None


# Module-level, like the Tapis service itself: a restarted Galaxy builds a new client
# and must still find the jobs the old one submitted.
_JOBS: dict[str, _LocalJob] = {}
_JOBS_LOCK = threading.Lock()


def _not_found(what: str) -> TapisApiError:
    return TapisApiError(404, f"{what} not found")


class LocalTapisClient:
    def __init__(self, *, python_path: str) -> None:
        # Galaxy's venv can't import galaxy.util without it; the runner renders it into the wrapper.
        self.python_path = python_path

    # -- jobs ------------------------------------------------------------

    def submit_job(self, request: dict[str, Any], *, token: str) -> dict[str, Any]:
        self._check_token(token)
        app_args = request.get("parameterSet", {}).get("appArgs", [])
        wrapper_paths = [arg["arg"] for arg in app_args if arg.get("name") == WRAPPER_APP_ARG_NAME]
        if len(wrapper_paths) != 1:
            raise TapisApiError(400, f"expected one {WRAPPER_APP_ARG_NAME} app arg, got {app_args!r}")
        wrapper_path = self._local_path(wrapper_paths[0])
        exec_dir = self._local_path(request["execSystemExecDir"])
        if not os.path.isfile(wrapper_path):
            raise TapisApiError(400, f"wrapper {wrapper_path} does not exist")
        job = _LocalJob(
            uuid=f"{uuid_module.uuid4()}-007",
            status=TapisJobStatus.QUEUED,
            exec_dir=request["execSystemExecDir"],
            tags=list(request.get("tags") or []),
        )
        with _JOBS_LOCK:
            _JOBS[job.uuid] = job
        thread = threading.Thread(
            target=self._run, args=(job, wrapper_path, exec_dir), name=f"local-tapis-{job.uuid}", daemon=True
        )
        thread.start()
        return {"uuid": job.uuid}

    def _run(self, job: _LocalJob, wrapper_path: str, exec_dir: str) -> None:
        try:
            returncode = self._run_wrapper(job, wrapper_path, exec_dir)
        except Exception as exc:
            # A job nobody can start must still end, or Galaxy polls it as queued forever.
            self._finish(job, TapisJobStatus.FAILED, f"could not run the wrapper: {type(exc).__name__}: {exc}")
            return
        if returncode is None:
            return
        if returncode == 0:
            self._finish(job, TapisJobStatus.FINISHED, None)
        else:
            self._finish(job, TapisJobStatus.FAILED, f"wrapper exited with code {returncode}")

    def _run_wrapper(self, job: _LocalJob, wrapper_path: str, exec_dir: str) -> int | None:
        env = {name: os.environ[name] for name in _INHERITED_ENV if name in os.environ}
        env["_tapisJobUUID"] = job.uuid
        env["SCRATCH"] = tempfile.gettempdir()
        # Tapis creates the exec dir itself before running the job.
        os.makedirs(exec_dir, exist_ok=True)
        with _JOBS_LOCK:
            if job.status != TapisJobStatus.QUEUED:
                return None
            with open(os.path.join(exec_dir, JOB_OUTPUT_FILE), "wb") as output:
                process = subprocess.Popen(
                    ["bash", "-c", _RUN_WITH_MODULE_STUB, wrapper_path],
                    cwd=exec_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            job.process = process
            job.status = TapisJobStatus.RUNNING
        return process.wait()

    @staticmethod
    def _finish(job: _LocalJob, status: TapisJobStatus, last_message: str | None) -> None:
        with _JOBS_LOCK:
            # A cancelled job stays cancelled whatever its killed wrapper exited with.
            if not is_terminal(job.status):
                job.status = status
                job.last_message = last_message

    def _job(self, uuid: str) -> _LocalJob:
        with _JOBS_LOCK:
            job = _JOBS.get(uuid)
        if job is None:
            raise _not_found(f"job {uuid}")
        return job

    def get_status(self, uuid: str, *, token: str) -> dict[str, Any]:
        self._check_token(token)
        return {"status": self._job(uuid).status.value}

    def get_job(self, uuid: str, *, token: str) -> dict[str, Any]:
        self._check_token(token)
        job = self._job(uuid)
        return {
            "uuid": job.uuid,
            "status": job.status.value,
            "lastMessage": job.last_message,
            "tags": list(job.tags),
            "execSystemExecDir": job.exec_dir,
        }

    def search_jobs_by_tag(self, tag: str, *, token: str) -> list[dict[str, Any]]:
        self._check_token(token)
        with _JOBS_LOCK:
            jobs = [job for job in _JOBS.values() if tag in job.tags]
        # Summaries, as a Tapis search returns them.
        return [{"uuid": job.uuid, "status": job.status.value} for job in jobs]

    def cancel_job(self, uuid: str, *, token: str) -> None:
        self._check_token(token)
        job = self._job(uuid)
        with _JOBS_LOCK:
            if is_terminal(job.status):
                raise TapisApiError(400, f"job {uuid} is already {job.status.value} and cannot be cancelled")
            job.status = TapisJobStatus.CANCELLED
            job.last_message = "job cancelled"
            process = job.process
        if process is not None:
            _kill_tree(process.pid)

    # -- systems ---------------------------------------------------------

    def get_system(self, system_id: str, *, token: str) -> dict[str, Any]:
        self._check_token(token)
        # Only the fields the per-user check reads; jobs here run as whoever runs Galaxy.
        return {"id": system_id, "effectiveUserId": "${apiUserId}", "isDynamicEffectiveUser": True}

    # -- files -----------------------------------------------------------

    def files_mkdir(self, system_id: str, path: str, *, token: str) -> None:
        self._check_token(token)
        os.makedirs(self._local_path(path), exist_ok=True)

    def files_upload(self, system_id: str, path: str, content: bytes, *, token: str) -> None:
        self._check_token(token)
        with open(self._writable_path(path), "wb") as fh:
            fh.write(content)

    def files_upload_from(self, system_id: str, path: str, local_path: str, *, token: str) -> None:
        self._check_token(token)
        shutil.copyfile(local_path, self._writable_path(path))

    def files_download(self, system_id: str, path: str, *, token: str) -> bytes:
        self._check_token(token)
        with open(self._readable_path(path), "rb") as fh:
            return fh.read()

    def files_download_to(
        self,
        system_id: str,
        path: str,
        local_path: str,
        *,
        token: str,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._check_token(token)
        part_path = f"{local_path}.part"
        shutil.copyfile(self._readable_path(path), part_path)
        os.replace(part_path, local_path)

    def files_delete(self, system_id: str, path: str, *, token: str) -> None:
        self._check_token(token)
        local = self._local_path(path)
        if os.path.isdir(local) and not os.path.islink(local):
            shutil.rmtree(local)
        elif os.path.lexists(local):
            os.unlink(local)

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def _check_token(token: str) -> None:
        if token != FAKE_ACCESS_TOKEN:
            raise TapisApiError(403, "the local Tapis client only accepts the fake token source's token")

    @staticmethod
    def _local_path(path: str) -> str:
        if not os.path.isabs(path):
            raise TapisApiError(400, f"path {path!r} is not absolute")
        return path

    def _readable_path(self, path: str) -> str:
        local = self._local_path(path)
        if not os.path.isfile(local):
            raise _not_found(f"file {path}")
        return local

    def _writable_path(self, path: str) -> str:
        # Strict on purpose: the Pulsar client is meant to create each directory first.
        local = self._local_path(path)
        if not os.path.isdir(os.path.dirname(local)):
            raise _not_found(f"directory {os.path.dirname(path)}")
        return local


def _kill_tree(pid: int) -> None:
    """Kill the wrapper and everything under it; Pulsar starts the tool in its own process group."""
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    # Freeze the whole tree before killing any of it: killing a child first would let the
    # wrapper go on to its next step (the status writer) before it is killed itself.
    processes = [parent]
    _suspend(parent)
    while True:
        try:
            descendants = parent.children(recursive=True)
        except psutil.NoSuchProcess:
            descendants = []
        new = [process for process in descendants if process not in processes]
        if not new:
            break
        for process in new:
            _suspend(process)
            processes.append(process)
    for process in processes:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(processes, timeout=10)


def _suspend(process: psutil.Process) -> None:
    try:
        process.suspend()
    except psutil.NoSuchProcess:
        pass
