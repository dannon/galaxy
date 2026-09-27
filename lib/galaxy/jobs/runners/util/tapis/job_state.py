"""The runner's per-job async state object.

:class:`TapisJobState` extends Galaxy's :class:`AsynchronousJobState` with the
handful of Tapis-specific fields the monitor and finish paths need: the Tapis
job UUID (which is also the Galaxy ``external_id``), the sealed manifest (kept as
a live reference *and* an on-disk path so recovery can reload it), a per-job
next-poll timestamp for backoff, and the last observed Tapis status.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import (
    Any,
)

from galaxy.jobs.job_destination import JobDestination
from galaxy.jobs.runners import AsynchronousJobState
from galaxy.jobs.runners.util.tapis.manifest import (
    MANIFEST_FILENAME,
    TapisJobManifest,
)


class TapisJobState(AsynchronousJobState):
    """Async job state carrying the Tapis UUID + sealed manifest.

    ``job_id`` on the base class is the external (Tapis) id; we mirror it into
    ``tapis_uuid`` for readability. ``manifest`` may be supplied as a live object
    or lazily reconstituted from ``manifest_path`` on first access (recovery).
    """

    def __init__(
        self,
        job_wrapper: Any,
        job_destination: JobDestination,
        *,
        files_dir: str | None = None,
        job_id: str | None = None,
        tapis_uuid: str | None = None,
        manifest: TapisJobManifest | None = None,
        manifest_path: str | None = None,
        next_poll_at: datetime | None = None,
        last_tapis_status: str | None = None,
    ) -> None:
        super().__init__(
            job_wrapper=job_wrapper,
            job_destination=job_destination,
            files_dir=files_dir,
            job_id=job_id,
        )
        self.tapis_uuid = tapis_uuid if tapis_uuid is not None else job_id
        self._manifest = manifest
        # Default the manifest path to the conventional location under the job
        # working dir so recovery works even when only files_dir is known.
        if manifest_path is None and files_dir is not None:
            manifest_path = os.path.join(files_dir, MANIFEST_FILENAME)
        self.manifest_path = manifest_path
        self.next_poll_at = next_poll_at
        self.last_tapis_status = last_tapis_status
        # Consecutive status-poll auth failures (service + owner token both
        # failed); the monitor fails the job once this crosses a bound rather
        # than polling a permanently-unreadable job forever.
        self.poll_failures = 0

    @property
    def manifest(self) -> TapisJobManifest | None:
        if self._manifest is None and self.manifest_path and os.path.exists(self.manifest_path):
            self._manifest = TapisJobManifest.read(self.manifest_path)
        return self._manifest

    @manifest.setter
    def manifest(self, value: TapisJobManifest | None) -> None:
        self._manifest = value
