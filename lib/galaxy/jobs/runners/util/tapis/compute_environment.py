"""The Tapis :class:`ComputeEnvironment` -- the *path-rewriting* half of staging.

Galaxy evaluates a tool's command line and generated config files against a
:class:`~galaxy.job_execution.compute_environment.ComputeEnvironment`, which
answers "where will this file live when the job runs?" for every input, output
and job directory. For a shared-filesystem runner those answers are just the
local paths; for a *staged* runner they are remote paths on the execution
system, and every rewrite is also a promise that Galaxy will put the file there.

:class:`PulsarComputeEnvironment` (``galaxy/jobs/runners/pulsar.py:1225``) makes
that promise by accumulating path-rewrite dicts that Pulsar's staging code reads
back afterwards. This class makes the same promise into the *manifest*: every
input/metadata/unstructured rewrite records a :class:`StagedFile` (so staging,
the Tapis ``fileInputs`` and the audit record all agree on "what moved where, as
whom"), while output and directory rewrites are pure functions of the
:class:`RemoteLayout`.

Crucially, this class is only authoritative inside the bounded execution surface
enforced by :mod:`galaxy.jobs.runners.util.tapis.surface`. Galaxy injects some local paths into the
command line without ever calling a rewrite here (``__app__``,
``__local_working_directory__``, legacy ``<command interpreter>``); those are
rejected up front, not silently mis-staged. See the design doc's "manifest is
only authoritative inside a bounded surface" section.

The remote-path *scheme* (module-level ``remote_*`` helpers) is deliberately pure
and importable without Galaxy so that ``queue_job`` sealing and the staging code
can reproduce the exact same paths and never drift from what got baked into the
command line.
"""

from __future__ import annotations

import hashlib
import os
from typing import (
    Any,
    cast,
)

from galaxy.job_execution.compute_environment import (
    ComputeEnvironment,
    dataset_path_to_extra_path,
)
from .manifest import (
    RemoteLayout,
    StagedFile,
    StagedFileRole,
    TapisJobManifest,
)

# Fixed remote basename for the tool version-probe output, matching Pulsar's
# remote_version_path_rewrite (path_mapper.py:59) so the value baked into the
# version command line is stable and reconstructable.
VERSION_BASENAME = "COMMAND_VERSION"

# Subdirectories under the remote working dir. Inputs, metadata and unstructured
# files are grouped so their basenames cannot collide with outputs (which live in
# the separate outputs dir) or with each other.
_INPUTS_SUBDIR = "inputs"
_UNSTRUCTURED_SUBDIR = "unstructured"


def _basename(path: Any) -> str:
    # Galaxy prepares jobs on a POSIX host, so os.path.basename is the local
    # separator; the remote join uses layout.sep separately.
    return os.path.basename(str(path))


def _remote_join(layout: RemoteLayout, *parts: Any) -> str:
    """Join path parts with the *execution system's* separator, not the local one.

    The exec system may differ from Galaxy's host, so os.path.join is wrong here
    (Pulsar has the same concern -- PathHelper/remote_join, path_mapper.py:82).
    """
    sep = layout.sep
    cleaned = []
    for index, part in enumerate(parts):
        text = str(part)
        cleaned.append(text.rstrip(sep) if index == 0 else text.strip(sep))
    return sep.join(cleaned)


# -- pure remote-path scheme (reused by staging/queue_job to avoid drift) ------


def remote_input_path(layout: RemoteLayout, local_path: Any) -> str:
    # Inputs land under staged_dir (execSystemInputDir), NOT the working dir --
    # the working dir is inside execSystemOutputDir and therefore archived, and
    # staged inputs must not be copied back into the Galaxy-owned store.
    return _remote_join(layout, layout.input_root, _INPUTS_SUBDIR, _basename(local_path))


def remote_input_metadata_path(layout: RemoteLayout, local_path: Any) -> str:
    # "metadata_" prefix matches Pulsar (path_mapper.py:55) and keeps a metadata
    # file from colliding with its own dataset when both basenames are equal.
    return _remote_join(layout, layout.input_root, _INPUTS_SUBDIR, f"metadata_{_basename(local_path)}")


def remote_unstructured_path(layout: RemoteLayout, local_path: Any) -> str:
    # Two unstructured sources can share a basename (different loc-file columns),
    # so disambiguate with a short hash of the full local path -- deterministic,
    # so repeated rewrites of the same value are idempotent.
    digest = hashlib.sha1(str(local_path).encode("utf-8")).hexdigest()[:8]
    return _remote_join(layout, layout.input_root, _UNSTRUCTURED_SUBDIR, f"{digest}_{_basename(local_path)}")


def remote_output_path(layout: RemoteLayout, local_path: Any) -> str:
    return _remote_join(layout, layout.outputs_dir, _basename(local_path))


def remote_version_path(layout: RemoteLayout) -> str:
    return _remote_join(layout, layout.outputs_dir, VERSION_BASENAME)


def tapis_url(system_id: str, path: Any) -> str:
    """Build a ``tapis://<system>/<path>`` source URL for a fileInputs entry.

    The path is interpreted relative to the Tapis system's ``rootDir``. We embed
    the Galaxy-side absolute path and assume the source system's ``rootDir`` maps
    onto it (``rootDir=/`` for the static dataset store).

    TODO(live-tenant): confirm the object-store-id -> store-relative path mapping
    against the real CWIC dataset-store system definition. If the store's rootDir
    is not "/", these URLs must be rebased; the StagedFile keeps object_store_id
    and the local path so staging can do that translation without a re-evaluation.
    """
    return f"tapis://{system_id}/{str(path).lstrip('/')}"


def _dataset_identifiers(dataset: Any) -> tuple[int | None, str | None, str | None]:
    """Pull (dataset id, uuid, object_store_id) off a DatasetInstance defensively.

    A HistoryDatasetAssociation carries these on its backing ``.dataset``
    (model/__init__.py:4679); getattr keeps this working for the lightweight fakes
    the unit tests inject.
    """
    backing = getattr(dataset, "dataset", None)
    dataset_id = getattr(backing, "id", None)
    if dataset_id is None:
        dataset_id = getattr(dataset, "dataset_id", None)
    uuid = getattr(backing, "uuid", None)
    object_store_id = getattr(backing, "object_store_id", None)
    return dataset_id, (str(uuid) if uuid is not None else None), object_store_id


class TapisComputeEnvironment(ComputeEnvironment):
    """A :class:`ComputeEnvironment` whose rewrites record into a Tapis manifest.

    Modeled on :class:`PulsarComputeEnvironment` (pulsar.py:1225): the same method
    contract, but each staging-relevant rewrite appends a :class:`StagedFile` to
    ``manifest`` (source system, remote path, dataset identity) instead of a
    Pulsar path-rewrite dict, and directory accessors return the pre-resolved
    :class:`RemoteLayout` rather than reading a live remote job config.

    Outputs are *not* recorded here -- ``queue_job`` seals declared outputs from
    ``job_io.get_output_fnames()`` (design doc, two-pass construction) using the
    same ``remote_output_path`` scheme, so there is exactly one place that decides
    each kind of path.
    """

    def __init__(self, job_wrapper: Any, manifest: TapisJobManifest, layout: RemoteLayout):
        super().__init__()  # sets self.materialized_objects on the real ABC
        if not hasattr(self, "materialized_objects"):
            self.materialized_objects = {}
        self._job_wrapper = job_wrapper
        self._manifest = manifest
        self._layout = layout
        # Pulsar precalculates local paths through the default (shared) compute
        # environment because prepare() later expunges the job (pulsar.py:1235).
        # We only need basenames, so this is a fidelity nicety (it resolves
        # materialized/false input paths); degrade gracefully for test fakes.
        try:
            self._local = job_wrapper.default_compute_environment()
        except Exception:
            self._local = None

    # -- local-path resolution ------------------------------------------------

    def _local_input_path(self, dataset: Any) -> str:
        if self._local is not None:
            try:
                rewrite = self._local.input_path_rewrite(dataset)
            except Exception:
                rewrite = None
            if rewrite:
                return str(rewrite)
        return str(dataset.get_file_name())

    def _local_output_path(self, dataset: Any) -> str:
        if self._local is not None:
            try:
                rewrite = self._local.output_path_rewrite(dataset)
            except Exception:
                rewrite = None
            if rewrite:
                return str(rewrite)
        return str(dataset.get_file_name())

    def _dataset_source_url(self, local_path: Any, remote_path: str) -> str:
        # With no Tapis-reachable dataset store (e.g. a Galaxy outside TACC), the
        # dataset is uploaded as the user straight to its remote path, like a
        # control file.
        if not self._manifest.dataset_store_system_id:
            return tapis_url(self._manifest.staging_system_id, remote_path)
        return tapis_url(self._manifest.dataset_store_system_id, local_path)

    # -- input rewrites (record staged files) ---------------------------------

    def input_path_rewrite(self, dataset: Any) -> str:
        local_path = self._local_input_path(dataset)
        dataset_id, dataset_uuid, object_store_id = _dataset_identifiers(dataset)
        staged = StagedFile(
            role=StagedFileRole.INPUT_DATASET,
            local_path=local_path,
            tapis_source_url=self._dataset_source_url(local_path, remote_input_path(self._layout, local_path)),
            remote_path=remote_input_path(self._layout, local_path),
            dataset_id=dataset_id,
            dataset_uuid=dataset_uuid,
            object_store_id=object_store_id,
        )
        return self._manifest.add_staged_file(staged)

    def input_extra_files_rewrite(self, dataset: Any) -> str:
        # Derive the extra-files remote path from the primary input path exactly
        # as Pulsar does (pulsar.py:1272) -- add_staged_file is idempotent, so the
        # primary is not double-recorded when a tool touches both.
        input_remote_path = self.input_path_rewrite(dataset)
        remote_extra_path = dataset_path_to_extra_path(input_remote_path)
        local_extra = getattr(dataset, "extra_files_path", None)
        if not local_extra:
            local_extra = dataset_path_to_extra_path(self._local_input_path(dataset))
        dataset_id, dataset_uuid, object_store_id = _dataset_identifiers(dataset)
        self._manifest.add_staged_file(
            StagedFile(
                role=StagedFileRole.INPUT_EXTRA_FILES,
                local_path=str(local_extra),
                tapis_source_url=self._dataset_source_url(local_extra, remote_extra_path),
                remote_path=remote_extra_path,
                dataset_id=dataset_id,
                dataset_uuid=dataset_uuid,
                object_store_id=object_store_id,
            )
        )
        return remote_extra_path

    def input_metadata_rewrite(self, dataset: Any, metadata_value: Any) -> str | None:
        # Only fired for FileParameter metadata (wrappers.py:320), whose value is a
        # local path; a falsy/no-value stays untouched.
        if not metadata_value:
            return None
        dataset_id, dataset_uuid, object_store_id = _dataset_identifiers(dataset)
        staged = StagedFile(
            role=StagedFileRole.INPUT_METADATA,
            local_path=str(metadata_value),
            tapis_source_url=self._dataset_source_url(
                metadata_value, remote_input_metadata_path(self._layout, metadata_value)
            ),
            remote_path=remote_input_metadata_path(self._layout, metadata_value),
            dataset_id=dataset_id,
            dataset_uuid=dataset_uuid,
            object_store_id=object_store_id,
        )
        return self._manifest.add_staged_file(staged)

    def unstructured_path_rewrite(self, path: Any) -> str | None:
        # Fired for select-option PATH_ATTRIBUTES values (wrappers.py:232), i.e.
        # loc-file / tool-data references. Only a genuine local file needs
        # staging; a non-path value (e.g. a build id like "hg38") is left as-is by
        # returning None. The real bound on unstructured usage is the surface
        # gate (surface.py) -- this os.path.exists check is a conservative
        # fallback, not a completeness guarantee.
        # TODO(live-tenant): confirm loc-file/tool-data cases against a real tool;
        # static detection of "is this a path" is partial by design.
        if not path or not os.path.exists(str(path)):
            return None
        staged = StagedFile(
            role=StagedFileRole.UNSTRUCTURED,
            local_path=str(path),
            # Unstructured refs are Galaxy-local files uploaded per job (not user
            # datasets in the object store), so they source from the staging
            # system, not the dataset store.
            tapis_source_url=tapis_url(self._manifest.staging_system_id, path),
            remote_path=remote_unstructured_path(self._layout, path),
        )
        return self._manifest.add_staged_file(staged)

    # -- output rewrites (pure; sealing records the ExpectedOutputs) -----------

    def output_path_rewrite(self, dataset: Any) -> str:
        return remote_output_path(self._layout, self._local_output_path(dataset))

    def output_extra_files_rewrite(self, dataset: Any) -> str:
        return dataset_path_to_extra_path(self.output_path_rewrite(dataset))

    # -- directory accessors (pure layout) ------------------------------------

    def output_names(self) -> list[str]:
        return cast(list[str], self._job_wrapper.job_io.get_output_basenames())

    def working_directory(self) -> str:
        return self._layout.working_dir

    def config_directory(self) -> str:
        return self._layout.configs_dir

    def env_config_directory(self) -> str:
        # Env setup files are cat'd from here before `cd` into working
        # (evaluation.py:864); Pulsar returns config_directory() (pulsar.py:1314).
        return self._layout.configs_dir

    def tool_directory(self) -> str:
        return self._layout.tools_dir

    def new_file_path(self) -> str:
        # Where tools dump discovered/new-file-path outputs; Pulsar points this at
        # the working dir (pulsar.py:1320) so the files land inside the archived
        # job tree for reconstruction.
        return self._layout.working_dir

    def version_path(self) -> str:
        return remote_version_path(self._layout)

    def sep(self) -> str:
        return self._layout.sep

    def home_directory(self) -> str | None:
        return self._target_to_directory(getattr(self._job_wrapper, "home_target", None))

    def tmp_directory(self) -> str | None:
        return self._target_to_directory(getattr(self._job_wrapper, "tmp_target", None))

    def _target_to_directory(self, target: str | None) -> str | None:
        # Mirrors PulsarComputeEnvironment._target_to_directory (pulsar.py:1338),
        # but resolves to concrete layout paths instead of Pulsar's runtime env
        # vars ($_GALAXY_JOB_TMP_DIR etc.), which a native Tapis app does not set.
        layout = self._layout
        if target is None:
            return None
        if target in ("job_tmp", "job_tmp_if_explicit"):
            return layout.tmp_dir
        if target in ("job_home", "shared_home"):
            return layout.home_dir
        if target == "pwd":
            return _remote_join(layout, layout.working_dir, "working")
        raise ValueError(f"Unknown target type [{target}]")

    def galaxy_url(self) -> str:
        return str(self._job_wrapper.get_destination_configuration("galaxy_infrastructure_url"))

    def get_file_sources_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], self._job_wrapper.job_io.file_sources_dict)
