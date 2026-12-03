"""Find each user's ``$SCRATCH`` on the execution system.

Pulsar job dirs live under the user's scratch, which Galaxy has to know before it
stages anything. The Files API can't expand ``$SCRATCH``, but Tapis can: a tiny job
whose exec dir is ``HOST_EVAL($SCRATCH)/...`` comes back from the submit call with the
path already expanded, so one throwaway ``/bin/true`` job per user tells us the root.
"""

import fcntl
import json
import logging
import os
import re
import threading
from contextlib import contextmanager
from typing import (
    Any,
)
from collections.abc import Iterator

from galaxy.jobs.runners.util.tapis.client import (
    TapisClient,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.request_params import WRAPPER_APP_ARG_NAME
from galaxy.jobs.runners.util.tapis.tokens import (
    TapisTokenError,
    UserTapisToken,
)

log = logging.getLogger(__name__)

PROBE_DIR_NAME = "_scratch_probe"
PROBE_TAG = "galaxy-scratch-probe"
PROBE_MAX_MINUTES = 5
_SEP = "\t"


def normalize_jobs_subdir(jobs_subdir: str) -> str:
    # Shared with the runner so the probe path and the real jobs dir can't diverge.
    return jobs_subdir.strip("/")


class ScratchRootResolver:
    """Resolves and caches ``tapis_username -> $SCRATCH`` for one tenant and exec system."""

    def __init__(
        self,
        tapis_client: TapisClient,
        *,
        tenant: str,
        exec_system_id: str,
        app_id: str,
        app_version: str,
        cache_path: str,
        jobs_subdir: str = "galaxy/pulsar",
    ) -> None:
        self._client = tapis_client
        self._tenant = tenant
        self._exec_system_id = exec_system_id
        self._app_id = app_id
        self._app_version = app_version
        self._cache_path = cache_path
        self._suffix = f"/{normalize_jobs_subdir(jobs_subdir)}/{PROBE_DIR_NAME}"
        self._key_locks: dict[str, threading.Lock] = {}
        self._key_locks_guard = threading.Lock()

    def _key(self, tapis_username: str) -> str:
        return f"{self._tenant}{_SEP}{self._exec_system_id}{_SEP}{tapis_username}"

    def _key_lock(self, key: str) -> threading.Lock:
        with self._key_locks_guard:
            return self._key_locks.setdefault(key, threading.Lock())

    def _load(self) -> dict[str, str]:
        try:
            with open(self._cache_path) as fh:
                data = json.load(fh)
        except (FileNotFoundError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @contextmanager
    def _locked_cache(self) -> Iterator[dict[str, str]]:
        os.makedirs(os.path.dirname(self._cache_path) or ".", exist_ok=True)
        with open(f"{self._cache_path}.lock", "a+") as lockf:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
            try:
                data = self._load()
                yield data
                tmp = f"{self._cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
                with open(tmp, "w") as fh:
                    json.dump(data, fh)
                os.replace(tmp, self._cache_path)
            finally:
                fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)

    def _cached(self, key: str, tapis_username: str) -> str | None:
        # A hand-edited or corrupt entry is a miss, so it gets re-probed and overwritten.
        value = self._load().get(key)
        return value if isinstance(value, str) and self._valid(value, tapis_username) else None

    @staticmethod
    def _valid(scratch: str, tapis_username: str) -> bool:
        return re.fullmatch(rf"/scratch/[0-9]+/{re.escape(tapis_username)}", scratch) is not None

    def resolve(self, tapis_username: str, token: UserTapisToken) -> str:
        key = self._key(tapis_username)
        cached = self._cached(key, tapis_username)
        if cached:
            return cached
        # One probe per key even when several jobs of a new user queue at once.
        with self._key_lock(key):
            cached = self._cached(key, tapis_username)
            if cached:
                return cached
            scratch = self._probe(tapis_username, token)
            with self._locked_cache() as data:
                data[key] = scratch
            return scratch

    def _probe(self, tapis_username: str, token: UserTapisToken) -> str:
        probe_dir = f"HOST_EVAL($SCRATCH){self._suffix}"
        request: dict[str, Any] = {
            "name": f"galaxy-scratch-probe-{tapis_username}",
            "appId": self._app_id,
            "appVersion": self._app_version,
            # Deliberately FORK: an instant /bin/true on the login node to expand $SCRATCH,
            # not worth a Slurm queue wait or an allocation charge.
            "jobType": "FORK",
            "execSystemId": self._exec_system_id,
            "execSystemExecDir": probe_dir,
            "execSystemOutputDir": probe_dir,
            "parameterSet": {"appArgs": [{"name": WRAPPER_APP_ARG_NAME, "arg": "/bin/true"}]},
            "tags": [PROBE_TAG],
            "maxMinutes": PROBE_MAX_MINUTES,
        }
        try:
            response = self._client.submit_job(request, token=token.access_token)
        except TapisTransientError:
            raise
        except Exception as exc:
            raise TapisTokenError(
                TapisTokenError.SCRATCH_UNRESOLVED,
                f"scratch probe job was refused: {type(exc).__name__}",
                system_id=self._exec_system_id,
            ) from exc
        return self._scratch_from_response(tapis_username, response)

    def _scratch_from_response(self, tapis_username: str, response: dict[str, Any]) -> str:
        exec_dir = response.get("execSystemExecDir")
        scratch = None
        if isinstance(exec_dir, str) and "HOST_EVAL" not in exec_dir and exec_dir.endswith(self._suffix):
            scratch = exec_dir[: -len(self._suffix)]
        if scratch is None or not self._valid(scratch, tapis_username):
            # The path is deliberately left out: it may belong to someone else.
            raise TapisTokenError(
                TapisTokenError.SCRATCH_UNRESOLVED,
                "scratch probe did not resolve to the user's own /scratch directory",
                system_id=self._exec_system_id,
            )
        return scratch
