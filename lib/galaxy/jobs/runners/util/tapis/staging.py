"""Turn a sealed manifest into what Tapis needs, and own the two ownership handoffs.

Three responsibilities, matching the two deliberately-different transfer paths in
the design (see galaxy-tapis-job-runner.md "The ownership handoff"):

* :meth:`Stager.build_file_inputs` -- every staged file (control files *and*
  datasets) becomes a Tapis ``fileInputs`` entry the job request cites.
* :meth:`Stager.stage_control_files` -- small Galaxy-authored files (wrapper,
  configs, tool script, env files, tool required files) are *uploaded as the
  user* into their own staging dir, so they land POSIX-owned by the user and the
  job's fetch of them is the user reading their own files. No ACLs, no groups.
* :meth:`Stager.grant_dataset_paths` / :meth:`Stager.release_dataset_paths` --
  large service-owned datasets stay on the static Galaxy-owned store; the job
  owner is granted per-path Tapis READ so Tapis' path-level authorization passes
  while POSIX passes as the static service account.

The grant lifecycle is the subtle part. Tapis file permissions are *durable*
(user, system, path) state, not job-scoped leases. Naive grant-at-submit /
revoke-at-finish has three failure modes the ``GrantLease`` + reference-count
design here defends against:

* **Concurrency race:** jobs A and B for the same user reference the same
  dataset. Without a refcount, A finishing revokes the grant while B is still in
  ``STAGING_INPUTS`` -- B's staging then fails an authorization check it passed
  seconds earlier. The refcount only revokes when the *last* holder releases.
* **Pre-existing-grant erasure:** the user may already hold a grant we did not
  create (a prior manual share, another workflow). ``prior_state`` records what
  existed before us so release *restores* rather than blindly deletes -- if the
  grant pre-existed, we never revoke it.
* **Non-finish cleanup:** rejected submission, staging failure, cancellation and
  crash recovery all have to release too; the refcount + persisted ledger make
  release idempotent and safe from any of those paths.

A simpler ``grant_policy="persistent"`` (grant once per user/dataset, never
revoke) is also offered and may be perfectly acceptable given Galaxy already
mediates all data access -- it is an explicit choice, not a default.

Dependency-free at import (stdlib + the injected client), so unit-testable
without Galaxy or a network.
"""

from __future__ import annotations

import fcntl
import json
import os
import posixpath
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import (
    Any,
)

from .manifest import (
    GrantLease,
    Permission,
    StagedFileRole,
    TapisJobManifest,
)
from .tokens import (
    ServiceTapisToken,
    UserTapisToken,
)

# Small Galaxy-authored files pushed to the user's staging dir as the user.
CONTROL_ROLES = frozenset(
    {
        StagedFileRole.WRAPPER,
        StagedFileRole.CONFIG_FILE,
        StagedFileRole.TOOL_SCRIPT,
        StagedFileRole.ENV_FILE,
        StagedFileRole.TOOL_REQUIRED_FILE,
        # loc-file / tool-data references. These are Galaxy-local files that the
        # rendered command line points at, so they must be uploaded like any other
        # control file -- without this they are named in fileInputs but never
        # transferred, and the job fails resolving a path that was never created.
        StagedFileRole.UNSTRUCTURED,
    }
)

# Large service-owned files that live on the static dataset store and need a
# per-path Tapis grant to the job owner (not an upload -- they already exist).
DATASET_ROLES = frozenset(
    {
        StagedFileRole.INPUT_DATASET,
        StagedFileRole.INPUT_EXTRA_FILES,
        StagedFileRole.INPUT_METADATA,
    }
)


def parse_tapis_url(url: str) -> tuple[str, str]:
    """Split ``tapis://<system>/<path>`` into ``(system_id, path)``.

    The returned path is rootDir-relative (no leading slash), matching how the
    Files API addresses objects.
    """
    if not url.startswith("tapis://"):
        raise ValueError(f"not a tapis url: {url!r}")
    system, _, path = url[len("tapis://") :].partition("/")
    if not system:
        raise ValueError(f"tapis url has no system: {url!r}")
    return system, path


class _GrantLedger:
    """Cross-job reference counter for durable Tapis file permissions.

    Persisted as a single JSON file in a shared state dir so concurrent Galaxy
    job handlers on the *same host* coordinate revocation under an flock. Each
    entry is ``{prior_state, refcount}`` keyed by (user, system, path).

    TODO(live-tenant): a file+flock ledger only coordinates handlers sharing a
    filesystem. A multi-host handler deployment needs shared storage for
    ``state_dir`` or a DB-backed counter; ``reconcile.py`` is the backstop that
    reaps grants a crashed handler failed to release.
    """

    _SEP = "\t"  # unlikely in a username / systemId / rootDir-relative path

    def __init__(self, path: str):
        self._path = path

    @staticmethod
    def key(username: str, system_id: str, path: str) -> str:
        return f"{username}{_GrantLedger._SEP}{system_id}{_GrantLedger._SEP}{path}"

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            with open(self._path) as fh:
                data = json.load(fh)
        except (FileNotFoundError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = f"{self._path}.tmp.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, self._path)  # atomic within the state dir

    @contextmanager
    def transaction(self) -> Iterator[dict[str, dict[str, Any]]]:
        """Yield the ledger dict under an exclusive lock; persist on clean exit."""
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        lock_path = f"{self._path}.lock"
        with open(lock_path, "a+") as lockf:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
            try:
                data = self._load()
                yield data
                self._save(data)
            finally:
                fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)


class Stager:
    """Builds fileInputs and executes the control-file upload / dataset-grant handoffs.

    ``client`` is a :class:`galaxy.jobs.runners.util.tapis.client.TapisClient` (or any object with
    the same ``files_*``/``*_file_permission`` methods); injected so tests need no
    network. ``grant_policy`` is ``"lease"`` (refcounted, prior-state-restoring)
    or ``"persistent"`` (grant once, never revoke). ``state_dir`` locates the
    shared grant ledger; it defaults to a temp dir but production should point it
    at storage shared by all job handlers (see :class:`_GrantLedger`).
    """

    def __init__(
        self,
        client: Any,
        *,
        grant_policy: str = "lease",
        state_dir: str | None = None,
    ):
        if grant_policy not in ("lease", "persistent"):
            raise ValueError(f"grant_policy must be 'lease' or 'persistent', got {grant_policy!r}")
        self._client = client
        self._policy = grant_policy
        self._state_dir = state_dir or os.path.join(tempfile.gettempdir(), "galaxy_tapis", "grants")
        self._ledger = _GrantLedger(os.path.join(self._state_dir, "grant_ledger.json"))

    # -- fileInputs ------------------------------------------------------

    def build_file_inputs(self, manifest: TapisJobManifest) -> list[dict[str, str]]:
        """Map every staged file to a Tapis ``fileInputs`` entry.

        ``targetPath`` MUST be relative to ``execSystemInputDir``. Tapis composes
        the destination by string concatenation --
        ``rootDir + execSystemInputDir + targetPath`` (JobFileManager.makeSystemUrl;
        a leading "/" is only de-duplicated, never treated as absolute). Emitting
        the absolute ``remote_path`` therefore double-nests every staged file
        under the job dir and every command-line path then points at nothing.

        ``..`` is rejected by Tapis' path sanitizer and Files clamps under
        rootDir, so every staged file must live under the input root -- which the
        staged/ layout guarantees. A file recorded outside it is a bug in the
        ComputeEnvironment or the seal step, so fail loudly at queue time rather
        than mis-stage it.
        """
        input_root = manifest.remote.input_root.rstrip("/")
        entries: list[dict[str, str]] = []
        for sf in manifest.staged_files:
            remote = sf.remote_path
            if not remote.startswith(f"{input_root}/"):
                raise ValueError(
                    f"staged file {sf.local_path!r} has remote_path {remote!r} outside the Tapis "
                    f"input root {input_root!r}; targetPath is always relative to execSystemInputDir"
                )
            entries.append({"sourceUrl": sf.tapis_source_url, "targetPath": remote[len(input_root) + 1 :]})
        return entries

    # -- control files: upload as the user -------------------------------

    def stage_control_files(self, manifest: TapisJobManifest, user_token: UserTapisToken) -> None:
        """Upload wrapper/config/tool-script/env/required files as the job owner.

        Each lands in the user's own staging dir (parsed from its
        ``tapis_source_url``), POSIX-owned by them, so the job's fetch is the user
        reading their own files. Datasets are not uploaded here -- they already
        live on the static store and are handled by :meth:`grant_dataset_paths`.
        """
        token = user_token.access_token
        made_dirs: set[tuple[str, str]] = set()
        upload_datasets = not manifest.dataset_store_system_id
        for sf in manifest.staged_files:
            if sf.role not in CONTROL_ROLES and not (upload_datasets and sf.role in DATASET_ROLES):
                continue
            if os.path.isdir(sf.local_path):
                raise ValueError(
                    f"cannot upload directory {sf.local_path!r}; directory inputs need a Tapis dataset store"
                )
            system_id, path = parse_tapis_url(sf.tapis_source_url)
            parent = posixpath.dirname(path)
            if parent and (system_id, parent) not in made_dirs:
                # Idempotent; ensures the user's staging subtree exists before upload.
                self._client.files_mkdir(system_id, parent, token=token)
                made_dirs.add((system_id, parent))
            with open(sf.local_path, "rb") as fh:
                content = fh.read()
            self._client.files_upload(system_id, path, content, token=token)

    # -- datasets: per-path grants on the static store -------------------

    def _dataset_paths(self, manifest: TapisJobManifest) -> list[tuple[str, str]]:
        """Unique (system, path) for dataset-store inputs needing a Tapis grant."""
        seen: set[tuple[str, str]] = set()
        out: list[tuple[str, str]] = []
        for sf in manifest.staged_files:
            if sf.role not in DATASET_ROLES:
                continue
            system_id, path = parse_tapis_url(sf.tapis_source_url)
            if system_id != manifest.dataset_store_system_id:
                continue  # user-owned/dynamic sources are referenced directly, no grant
            key = (system_id, path)
            if key not in seen:
                seen.add(key)
                out.append(key)
        return out

    def grant_dataset_paths(self, manifest: TapisJobManifest, service_token: ServiceTapisToken) -> None:
        """Grant the job owner READ on each dataset path, recording a GrantLease.

        Only the static store's owner (the service identity) can grant these, so
        this is deliberately a service-token operation. Under ``lease`` policy the
        grant is refcounted per (user, system, path) with prior state recorded;
        under ``persistent`` policy each path is granted once and never revoked.
        """
        username = manifest.tapis_username
        token = service_token.access_token
        paths = self._dataset_paths(manifest)

        if self._policy == "persistent":
            for system_id, path in paths:
                prior = self._client.get_file_permission(system_id, path, username, token=token)
                if prior is None:
                    self._client.grant_file_permission(system_id, path, username, Permission.READ.value, token=token)
                manifest.add_grant_lease(self._lease(manifest, system_id, path, prior))
            return

        with self._ledger.transaction() as ledger:
            for system_id, path in paths:
                key = _GrantLedger.key(username, system_id, path)
                entry = ledger.get(key)
                if entry is None:
                    prior = self._client.get_file_permission(system_id, path, username, token=token)
                    if prior is None:
                        # Only grant what nobody granted before us; never widen an
                        # existing permission (prior may already be MODIFY).
                        self._client.grant_file_permission(
                            system_id, path, username, Permission.READ.value, token=token
                        )
                    ledger[key] = {"prior_state": prior, "refcount": 1}
                else:
                    entry["refcount"] += 1
                manifest.add_grant_lease(self._lease(manifest, system_id, path, ledger[key]["prior_state"]))

    def release_dataset_paths(self, manifest: TapisJobManifest, service_token: ServiceTapisToken) -> None:
        """Release the grants recorded in the manifest, restoring prior state.

        No-op under ``persistent`` policy. Under ``lease`` policy: decrement the
        refcount, and only when the last holder drops *and* we were the ones who
        created the grant (``prior_state is None``) do we revoke -- a pre-existing
        grant is left untouched.
        """
        if self._policy == "persistent":
            return

        token = service_token.access_token
        with self._ledger.transaction() as ledger:
            for lease in manifest.grant_leases:
                key = _GrantLedger.key(lease.tapis_username, lease.system_id, lease.path)
                entry = ledger.get(key)
                if entry is None:
                    # No shared record (crash/reconciliation path). Revoke only if
                    # this lease created the grant; restoring a pre-existing grant
                    # means leaving it alone.
                    if lease.prior_state is None:
                        self._client.revoke_file_permission(
                            lease.system_id, lease.path, lease.tapis_username, token=token
                        )
                    continue
                entry["refcount"] -= 1
                if entry["refcount"] <= 0:
                    if entry["prior_state"] is None:
                        self._client.revoke_file_permission(
                            lease.system_id, lease.path, lease.tapis_username, token=token
                        )
                    del ledger[key]

    def grant_archive_path(self, manifest: TapisJobManifest, service_token: ServiceTapisToken) -> None:
        """Grant the job owner MODIFY on the archive dir, recording a GrantLease.

        Tapis archives the job's outputs to ``archive_system_dir`` *as the job
        owner*, and the owner's Tapis path authorization is a gate independent of
        POSIX even on a static-effectiveUserId store (design doc: "both gates must
        pass"; the Systems docs say per-path READ/MODIFY is enforced for the
        requesting user even on a static system). Without this MODIFY grant a real
        job runs and then fails at the ARCHIVING stage. Only the static store's
        owner (the service identity) can grant it. Refcounted + prior-state
        restored like the dataset READ grants; :meth:`release_dataset_paths`
        releases it too (it iterates every lease in the manifest). No-op unless
        the archive lives on the Galaxy-owned static store.
        """
        if manifest.archive_system_id != manifest.dataset_store_system_id:
            # Archive is on a user-owned/dynamic system: the owner already has
            # native access, no Tapis grant needed.
            return
        username = manifest.tapis_username
        token = service_token.access_token
        system_id, path = manifest.archive_system_id, manifest.archive_system_dir

        if self._policy == "persistent":
            prior = self._client.get_file_permission(system_id, path, username, token=token)
            if prior != Permission.MODIFY.value:
                self._client.grant_file_permission(system_id, path, username, Permission.MODIFY.value, token=token)
            manifest.add_grant_lease(self._lease(manifest, system_id, path, prior, Permission.MODIFY))
            return

        with self._ledger.transaction() as ledger:
            key = _GrantLedger.key(username, system_id, path)
            entry = ledger.get(key)
            if entry is None:
                prior = self._client.get_file_permission(system_id, path, username, token=token)
                if prior != Permission.MODIFY.value:
                    self._client.grant_file_permission(system_id, path, username, Permission.MODIFY.value, token=token)
                ledger[key] = {"prior_state": prior, "refcount": 1}
            else:
                entry["refcount"] += 1
            manifest.add_grant_lease(
                self._lease(manifest, system_id, path, ledger[key]["prior_state"], Permission.MODIFY)
            )

    def _lease(
        self,
        manifest: TapisJobManifest,
        system_id: str,
        path: str,
        prior_state: str | None,
        permission: Permission = Permission.READ,
    ) -> GrantLease:
        return GrantLease(
            system_id=system_id,
            path=path,
            tapis_username=manifest.tapis_username,
            permission=permission,
            prior_state=prior_state,
            acquired_by_job=manifest.galaxy_job_id,
            acquired_by_attempt=manifest.attempt,
        )
