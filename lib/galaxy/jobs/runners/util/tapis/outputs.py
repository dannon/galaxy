"""Reconstruct the local job working directory from a Tapis archive.

Tapis archives a directory tree to the Galaxy-owned static store; Galaxy's stock
finish path expects a *local* job directory that looks exactly as if the job had
run locally. This module downloads the archived subtree and lays it out so the
unmodified ``_finish_or_resubmit_job`` -> ``job_wrapper.finish()`` path (with
``check_tool_output``, discovered-collection collection, and external metadata)
runs without change.

Three rules from the design (galaxy-tapis-job-runner.md "Output reconstruction"),
each load-bearing:

* **Do not pre-move declared outputs.** With ``outputs_to_working_directory`` on,
  stock ``finish()`` itself does ``shutil.move(false_path -> real_path)``
  (lib/galaxy/jobs/__init__.py:2123). We restore each declared output at its
  local ``false_path`` (the manifest's ``galaxy_destination``) and stop; moving
  it to ``real_path`` here would only survive by falling into an ``except OSError``
  written for restart recovery.
* **Restore extra-files under the exact names Galaxy looks for.**
  ``collect_extra_files`` reads ``outputs/dataset_<uuid>_files`` (or the real
  extra-files path) -- it does not infer names from an arbitrary layout
  (lib/galaxy/job_execution/output_collect.py:644). Because the archive mirrors
  the remote job dir, and the remote job dir mirrors Galaxy's own layout, a
  faithful mirror lands those trees under the right names automatically.
* **The fixed files must exist before finish starts.** ``_collect_job_output``
  opens ``galaxy_<id>.o``/``.e`` and fails the job if absent
  (lib/galaxy/jobs/runners/__init__.py:952); the exit-code file and
  ``outputs/tool_stdout``/``tool_stderr`` are read by finish too. We create empty
  ones for anything the tool never wrote -- a missing ``.ec`` reads as exit 0 by
  design (output_collect.py:620), which we preserve by leaving it empty rather
  than seeding it from Tapis' ``remoteResultInfo``.

Archive scope (excluding staged inputs, control files, env files and any
credentials from what Tapis archives) is the runner's ``archiveFilter``
responsibility; this module trusts that scoping and faithfully mirrors whatever
is under ``archive_system_dir``.

Dependency-free at import (stdlib + the injected client), so unit-testable
without Galaxy or a network.
"""

from __future__ import annotations

import os
import posixpath
import shutil
from collections.abc import Iterator
from typing import (
    Any,
)

from .manifest import (
    ExpectedOutputKind,
    TapisJobManifest,
)


def _remote_join(base: str, rel: str) -> str:
    """Join a rootDir-relative base with an archive-relative path (posix)."""
    if not rel:
        return base
    return f"{base.rstrip('/')}/{rel.lstrip('/')}"


class MissingExitCodeError(RuntimeError):
    """The archive contained no exit-code file, so the run cannot be judged.

    Galaxy reads a missing, empty or unparseable ``.ec`` as exit 0
    (job_execution/output_collect.py:620), so synthesizing one here would turn an
    infrastructure failure -- a wrapper that died before writing it, a partial
    archive -- into a successful job. Absence of evidence is not evidence of
    success; the caller must fail the job instead.
    """


class OutputReconstructor:
    """Downloads an archived job tree and lays out the local job working dir.

    ``client`` is a :class:`galaxy.jobs.runners.util.tapis.client.TapisClient` (or any object with
    ``files_list``/``files_download``); injected for testability.
    """

    def __init__(self, client: Any):
        self._client = client

    def reconstruct(self, manifest: TapisJobManifest, job_wrapper: Any, *, token: str) -> None:
        """Materialize the local job working dir from the manifest's archive.

        ``token`` is the raw Tapis access token used for the Files reads (the
        archive is service-owned on the static store, so the runner passes the
        service token here).
        """
        local_job_dir = job_wrapper.working_directory
        id_tag = str(job_wrapper.get_id_tag())
        system = manifest.archive_system_id
        base = manifest.archive_system_dir

        # 1. Mirror the whole archived subtree so the local dir looks like a local
        #    run -- this brings back from_work_dir, discovered/dynamic outputs,
        #    galaxy.json, version output, metadata and extra-files trees whose
        #    exact contents cannot be enumerated ahead of the run.
        for rel in self._walk_archive(system, base, token):
            dest = os.path.join(local_job_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            data = self._client.files_download(system, _remote_join(base, rel), token=token)
            with open(dest, "wb") as fh:
                fh.write(data)

        # 2. Declared outputs must sit at their exact local false_path. NEVER move
        #    to real_path -- stock finish() does that (jobs/__init__.py:2123). The
        #    faithful mirror usually already placed it (outputs_to_working_directory
        #    => false_path is under the job dir); only copy when the destination is
        #    elsewhere (e.g. outputs_to_working_directory off => false==real path).
        for out in manifest.outputs_by_kind(ExpectedOutputKind.DECLARED):
            if not out.galaxy_destination:
                continue
            dest = out.galaxy_destination
            mirrored = os.path.join(local_job_dir, *out.remote_path_or_pattern.split("/"))
            if os.path.abspath(dest) == os.path.abspath(mirrored):
                continue  # already in place from the mirror
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            if os.path.exists(mirrored):
                shutil.copyfile(mirrored, dest)
            else:
                data = self._client.files_download(system, _remote_join(base, out.remote_path_or_pattern), token=token)
                with open(dest, "wb") as fh:
                    fh.write(data)

        # 3. Guarantee the fixed *stream* files finish() reads exist even if the
        #    tool never produced them, so collection fails loudly on real problems,
        #    not on a missing stream file. Empty streams are unremarkable.
        self._ensure_empty(os.path.join(local_job_dir, f"galaxy_{id_tag}.o"))
        self._ensure_empty(os.path.join(local_job_dir, f"galaxy_{id_tag}.e"))
        self._ensure_empty(os.path.join(local_job_dir, "outputs", "tool_stdout"))
        self._ensure_empty(os.path.join(local_job_dir, "outputs", "tool_stderr"))

        # 4. The exit code is different in kind: it is the evidence the run is
        #    judged by, so it is never synthesized. See MissingExitCodeError.
        ec_path = os.path.join(local_job_dir, f"galaxy_{id_tag}.ec")
        if not os.path.exists(ec_path):
            raise MissingExitCodeError(
                f"archive {system}:{base} contained no galaxy_{id_tag}.ec; "
                "the remote wrapper did not record an exit code"
            )

    def _walk_archive(self, system: str, base: str, token: str, rel: str = "") -> Iterator[str]:
        """Yield archive-relative paths of every file under ``base`` (recursive).

        Tapis' Files list returns one directory level; we recurse ourselves so a
        canned per-path listing composes in tests and so we never depend on a
        server-side recursive flag.
        """
        listing_path = _remote_join(base, rel) if rel else base
        for entry in self._client.files_list(system, listing_path, token=token):
            name = entry.get("name") or posixpath.basename(str(entry.get("path", "")).rstrip("/"))
            if not name or name in (".", ".."):
                continue
            etype = str(entry.get("type", "file")).lower()
            child_rel = f"{rel}/{name}" if rel else name
            if etype in ("dir", "directory"):
                yield from self._walk_archive(system, base, token, child_rel)
            else:
                yield child_rel

    @staticmethod
    def _ensure_empty(path: str) -> None:
        if os.path.exists(path):
            return
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w"):
            pass
