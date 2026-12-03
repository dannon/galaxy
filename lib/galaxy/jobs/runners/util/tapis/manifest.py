"""The Tapis job manifest -- the single source of truth for a staged job.

The manifest is built in two passes (see runner.queue_job):

1. During ``job_wrapper.prepare(compute_environment=ce)`` the
   :class:`~galaxy.jobs.runners.util.tapis.compute_environment.TapisComputeEnvironment` *records* a
   :class:`StagedFile` for every path it rewrites into the tool command line.
2. ``queue_job`` then *seals* the manifest by adding the wrapper, config files,
   tool script, env files, required files, work-dir output pairs, declared
   outputs and the fixed outputs (exit code, tool stdout/stderr, version file,
   metadata dir).

The Tapis job request, the output-reconstruction step and recovery/reconciliation
all consume the sealed manifest, so there is one description of "what moved where,
as whom" -- which also serves as a per-job audit record persisted at
``<job working dir>/tapis_manifest.json``.

IMPORTANT: the manifest is only *authoritative* within an explicitly bounded
supported execution surface. Galaxy injects some local paths into the command
line without ever calling a ComputeEnvironment rewrite (e.g. ``__local_working_directory__``
and ``__app__`` in tools/evaluation.py). Those are rejected up-front by
:mod:`galaxy.jobs.runners.util.tapis.surface`, not silently mis-staged.

This module is dependency-free (stdlib only) so it can be unit-tested without a
Galaxy environment.
"""

from __future__ import annotations

import json
from dataclasses import (
    asdict,
    dataclass,
    field,
)
from enum import Enum
from typing import (
    Any,
)

MANIFEST_VERSION = 1


class StagedFileRole(str, Enum):
    """Why a file is being staged to the execution system."""

    INPUT_DATASET = "input_dataset"
    INPUT_EXTRA_FILES = "input_extra_files"
    INPUT_METADATA = "input_metadata"
    CONFIG_FILE = "config_file"
    TOOL_SCRIPT = "tool_script"
    TOOL_REQUIRED_FILE = "tool_required_file"
    WRAPPER = "wrapper"
    ENV_FILE = "env_file"
    UNSTRUCTURED = "unstructured"


class ExpectedOutputKind(str, Enum):
    """A thing the job produces that Galaxy must recover after archiving."""

    DECLARED = "declared"
    FROM_WORK_DIR = "from_work_dir"
    DYNAMIC_PATTERN = "dynamic_pattern"
    GALAXY_JSON = "galaxy_json"
    VERSION_FILE = "version_file"
    TOOL_STDOUT = "tool_stdout"
    TOOL_STDERR = "tool_stderr"
    JOB_STDOUT = "job_stdout"
    JOB_STDERR = "job_stderr"
    EXIT_CODE = "exit_code"
    METADATA_DIR = "metadata_dir"
    EXTRA_FILES_DIR = "extra_files_dir"


class Permission(str, Enum):
    READ = "READ"
    MODIFY = "MODIFY"


@dataclass
class StagedFile:
    """A file that must exist on the execution system before the job runs.

    ``local_path`` is the Galaxy-side source; ``tapis_source_url`` is the
    ``tapis://<system>/<path>`` the job's ``fileInputs`` cite; ``remote_path`` is
    the absolute execution-system path embedded in the command line. For
    datasets staged from Galaxy's object store the ``dataset_*`` and
    ``object_store_id`` fields are populated so staging can grant per-path Tapis
    permissions and so the audit record is complete.
    """

    role: StagedFileRole
    local_path: str
    tapis_source_url: str
    remote_path: str
    dataset_id: int | None = None
    dataset_uuid: str | None = None
    object_store_id: str | None = None
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["role"] = self.role.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StagedFile:
        d = dict(d)
        d["role"] = StagedFileRole(d["role"])
        return cls(**d)


@dataclass
class ExpectedOutput:
    """Something the job produces that must be materialized locally at finish.

    ``remote_path_or_pattern`` is relative to the remote job directory (which is
    also the archive-relative path). ``galaxy_destination`` is the exact local
    path for *declared* outputs; it is ``None`` for discovered/dynamic kinds,
    which Galaxy's collection machinery resolves after reconstruction.
    """

    kind: ExpectedOutputKind
    remote_path_or_pattern: str
    galaxy_destination: str | None = None
    dataset_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["kind"] = self.kind.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ExpectedOutput:
        d = dict(d)
        d["kind"] = ExpectedOutputKind(d["kind"])
        return cls(**d)


@dataclass
class RemoteLayout:
    """The deterministic execution-system directory layout for one job.

    Galaxy dictates this (rather than reading it back from a live agent, as
    Pulsar does) because tool evaluation embeds absolute paths *before* the job
    is submitted, and Tapis macros (``${JobUUID}`` etc.) only resolve while the
    submission is processed. All paths are interpreted relative to the Tapis
    system's ``rootDir``.

    THE SPLIT MATTERS. Each job gets two sibling trees:

    * ``staged_dir`` -- ``execSystemInputDir`` *and* ``execSystemExecDir``.
      Everything staged *in*: input datasets, extra-files trees, input metadata,
      generated config files, env-var files (which can carry OIDC tokens or an
      API key), tool required-files, and the wrapper. Tapis also unpacks the ZIP
      app and writes ``tapisjob.sh``/``tapisjob.env`` into the exec dir.
    * ``job_dir`` -- ``execSystemOutputDir``, and therefore *the archived tree*.
      Only what the job produces: ``working/``, ``outputs/``, ``metadata/``, and
      the ``.o``/``.e``/``.ec`` files.

    Siblings, not nested, for two reasons. It lets the archive declaration be the
    name-free "everything under execSystemOutputDir" -- which is the only way
    discovered outputs (names unknown until after the run) come back at all --
    and it keeps staged secrets out of the Galaxy-owned archive store. It also
    means NO ``archiveFilter`` is needed: any non-empty filter degrades archiving
    from one whole-subtree transfer element to one element per file.

    ``tmp_dir`` sits under ``staged_dir`` on purpose, so scratch is not copied a
    second time into the archive.
    """

    job_dir: str
    working_dir: str
    configs_dir: str
    tools_dir: str
    outputs_dir: str
    metadata_dir: str
    tmp_dir: str
    # execSystemInputDir + execSystemExecDir. Defaulted only so a manifest
    # written before the split still deserializes; new manifests always set it.
    staged_dir: str = ""
    home_dir: str | None = None
    sep: str = "/"

    @property
    def input_root(self) -> str:
        """The dir Tapis roots every ``fileInputs.targetPath`` at.

        Tapis concatenates ``rootDir + execSystemInputDir + targetPath``, so
        targetPath MUST be relative to this -- never an absolute host path.
        """
        return self.staged_dir or self.job_dir

    @property
    def inputs_dir(self) -> str:
        """Where staged input datasets land (under staged_dir, never archived)."""
        return f"{self.input_root.rstrip('/')}{self.sep}inputs"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RemoteLayout:
        return cls(**d)


@dataclass
class GrantLease:
    """A per-path Tapis permission grant with enough state to revoke safely.

    Files permissions are durable (user, system, path) state -- *not* job-scoped
    leases -- so naive "grant at submit, revoke at finish" races between
    concurrent jobs on the same dataset and can erase a pre-existing grant we did
    not create. ``prior_state`` records what existed before us so revocation can
    restore rather than blindly delete; staging reference-counts leases per
    (tapis_username, system_id, path) and only releases when the last holder
    drops. See staging.py. (A simpler "persistent grant, never revoke" policy is
    also acceptable and is selectable there.)
    """

    system_id: str
    path: str
    tapis_username: str
    permission: Permission
    prior_state: str | None = None
    acquired_by_job: int | None = None
    acquired_by_attempt: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["permission"] = self.permission.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> GrantLease:
        d = dict(d)
        d["permission"] = Permission(d["permission"])
        return cls(**d)


@dataclass
class TapisJobManifest:
    """Everything needed to submit, monitor, reap, recover and audit one job."""

    galaxy_job_id: int
    attempt: int
    tapis_tenant: str
    tapis_username: str  # from the token's tapis/username claim, never config
    exec_system_id: str
    staging_system_id: str
    dataset_store_system_id: str | None  # the static Galaxy-owned store; None uploads datasets as the user
    archive_system_id: str
    archive_system_dir: str
    remote: RemoteLayout
    staged_files: list[StagedFile] = field(default_factory=list)
    expected_outputs: list[ExpectedOutput] = field(default_factory=list)
    grant_leases: list[GrantLease] = field(default_factory=list)
    manifest_version: int = MANIFEST_VERSION
    submit_marker: str | None = None  # written BEFORE POST /submit (idempotency)
    tapis_job_uuid: str | None = None  # written after
    sealed: bool = False

    # -- building --------------------------------------------------------

    def add_staged_file(self, staged: StagedFile) -> str:
        """Record a staged file and return the absolute remote path to embed.

        Idempotent on ``local_path``: if the same source is recorded twice
        (Galaxy constructs some wrappers eagerly), the existing remote path is
        returned rather than duplicating the entry.
        """
        for existing in self.staged_files:
            if existing.local_path == staged.local_path and existing.role == staged.role:
                return existing.remote_path
        self.staged_files.append(staged)
        return staged.remote_path

    def add_expected_output(self, output: ExpectedOutput) -> None:
        self.expected_outputs.append(output)

    def add_grant_lease(self, lease: GrantLease) -> None:
        self.grant_leases.append(lease)

    def seal(self) -> TapisJobManifest:
        self.sealed = True
        return self

    # -- lookup ----------------------------------------------------------

    def staged_by_role(self, role: StagedFileRole) -> list[StagedFile]:
        return [s for s in self.staged_files if s.role == role]

    def outputs_by_kind(self, kind: ExpectedOutputKind) -> list[ExpectedOutput]:
        return [o for o in self.expected_outputs if o.kind == kind]

    # -- (de)serialization ----------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_version": self.manifest_version,
            "galaxy_job_id": self.galaxy_job_id,
            "attempt": self.attempt,
            "tapis_tenant": self.tapis_tenant,
            "tapis_username": self.tapis_username,
            "exec_system_id": self.exec_system_id,
            "staging_system_id": self.staging_system_id,
            "dataset_store_system_id": self.dataset_store_system_id,
            "archive_system_id": self.archive_system_id,
            "archive_system_dir": self.archive_system_dir,
            "remote": self.remote.to_dict(),
            "staged_files": [s.to_dict() for s in self.staged_files],
            "expected_outputs": [o.to_dict() for o in self.expected_outputs],
            "grant_leases": [g.to_dict() for g in self.grant_leases],
            "submit_marker": self.submit_marker,
            "tapis_job_uuid": self.tapis_job_uuid,
            "sealed": self.sealed,
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TapisJobManifest:
        return cls(
            galaxy_job_id=d["galaxy_job_id"],
            attempt=d["attempt"],
            tapis_tenant=d["tapis_tenant"],
            tapis_username=d["tapis_username"],
            exec_system_id=d["exec_system_id"],
            staging_system_id=d["staging_system_id"],
            dataset_store_system_id=d["dataset_store_system_id"],
            archive_system_id=d["archive_system_id"],
            archive_system_dir=d["archive_system_dir"],
            remote=RemoteLayout.from_dict(d["remote"]),
            staged_files=[StagedFile.from_dict(s) for s in d.get("staged_files", [])],
            expected_outputs=[ExpectedOutput.from_dict(o) for o in d.get("expected_outputs", [])],
            grant_leases=[GrantLease.from_dict(g) for g in d.get("grant_leases", [])],
            manifest_version=d.get("manifest_version", MANIFEST_VERSION),
            submit_marker=d.get("submit_marker"),
            tapis_job_uuid=d.get("tapis_job_uuid"),
            sealed=d.get("sealed", False),
        )

    @classmethod
    def from_json(cls, text: str) -> TapisJobManifest:
        return cls.from_dict(json.loads(text))

    def write(self, path: str) -> None:
        with open(path, "w") as fh:
            fh.write(self.to_json())

    @classmethod
    def read(cls, path: str) -> TapisJobManifest:
        with open(path) as fh:
            return cls.from_json(fh.read())


MANIFEST_FILENAME = "tapis_manifest.json"
