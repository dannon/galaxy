"""Unit tests for :class:`TapisComputeEnvironment`.

These subclass-and-instantiate the *real* Galaxy ``ComputeEnvironment`` ABC, so
instantiating the class only succeeds if every abstractmethod is implemented. The fakes are the minimum a rewrite/accessor
touches -- we are testing path recording and layout wiring, not Galaxy's tool
evaluation.
"""

import types
from typing import (
    Any,
)

from galaxy.jobs.runners.util.tapis.compute_environment import TapisComputeEnvironment
from galaxy.jobs.runners.util.tapis.manifest import (
    RemoteLayout,
    StagedFileRole,
    TapisJobManifest,
)


def _layout() -> RemoteLayout:
    # staged/ (staged in, never archived) and job/ (execSystemOutputDir, the
    # archived tree) are siblings -- see RemoteLayout.
    return RemoteLayout(
        job_dir="/work/jobs/42-0/job",
        staged_dir="/work/jobs/42-0/staged",
        working_dir="/work/jobs/42-0/job/working",
        outputs_dir="/work/jobs/42-0/job/outputs",
        metadata_dir="/work/jobs/42-0/job/metadata",
        configs_dir="/work/jobs/42-0/staged/configs",
        tools_dir="/work/jobs/42-0/staged/tools",
        tmp_dir="/work/jobs/42-0/staged/tmp",
        home_dir="/work/jobs/42-0/staged/home",
    )


def _manifest() -> TapisJobManifest:
    return TapisJobManifest(
        galaxy_job_id=42,
        attempt=0,
        tapis_tenant="cwic",
        tapis_username="user1",
        exec_system_id="ls6",
        staging_system_id="stage",
        dataset_store_system_id="store",
        archive_system_id="arch",
        archive_system_dir="/arch/42-0",
        remote=_layout(),
    )


class _FakeDataset:
    def __init__(self, path, *, extra=None, ds_id=5, uuid="abc-uuid", object_store_id="os1"):
        self._path = path
        self.extra_files_path = extra if extra is not None else f"{path[:-4]}_files"
        self.dataset = types.SimpleNamespace(id=ds_id, uuid=uuid, object_store_id=object_store_id)
        self.dataset_id = ds_id

    def get_file_name(self, sync_cache=True):
        return self._path


class _FakeJobIO:
    file_sources_dict: dict[str, Any] = {"sources": []}

    def get_output_basenames(self):
        return ["dataset_9.dat"]


class _FakeJobWrapper:
    home_target: str | None = None
    tmp_target: str | None = None

    def __init__(self):
        self.job_io = _FakeJobIO()

    # Deliberately no default_compute_environment(): exercises the graceful
    # fallback to dataset.get_file_name() for local path resolution.

    def get_destination_configuration(self, key, default=None):
        assert key == "galaxy_infrastructure_url"
        return "https://galaxy.example/"


def _ce(manifest=None):
    manifest = manifest if manifest is not None else _manifest()
    return TapisComputeEnvironment(_FakeJobWrapper(), manifest, _layout()), manifest


def test_instantiable_all_abstract_methods_implemented():
    # Instantiating an ABCMeta subclass raises TypeError unless every
    # abstractmethod is overridden -- so this alone proves completeness.
    ce, _ = _ce()
    assert isinstance(ce, TapisComputeEnvironment)


def test_input_path_rewrite_records_staged_file():
    ce, manifest = _ce()
    ds = _FakeDataset("/galaxy/files/dataset_5.dat")

    remote = ce.input_path_rewrite(ds)

    assert remote == "/work/jobs/42-0/staged/inputs/dataset_5.dat"
    staged = manifest.staged_by_role(StagedFileRole.INPUT_DATASET)
    assert len(staged) == 1
    entry = staged[0]
    assert entry.remote_path == remote
    assert entry.local_path == "/galaxy/files/dataset_5.dat"
    assert entry.tapis_source_url == "tapis://store/galaxy/files/dataset_5.dat"
    assert entry.dataset_id == 5
    assert entry.dataset_uuid == "abc-uuid"
    assert entry.object_store_id == "os1"


def test_input_path_rewrite_is_idempotent():
    ce, manifest = _ce()
    ds = _FakeDataset("/galaxy/files/dataset_5.dat")
    first = ce.input_path_rewrite(ds)
    second = ce.input_path_rewrite(ds)
    assert first == second
    assert len(manifest.staged_by_role(StagedFileRole.INPUT_DATASET)) == 1


def test_input_extra_files_rewrite_records_extra_and_reuses_primary():
    ce, manifest = _ce()
    ds = _FakeDataset("/galaxy/files/dataset_5.dat", extra="/galaxy/files/dataset_5_files")

    remote_extra = ce.input_extra_files_rewrite(ds)

    assert remote_extra == "/work/jobs/42-0/staged/inputs/dataset_5_files"
    extras = manifest.staged_by_role(StagedFileRole.INPUT_EXTRA_FILES)
    assert len(extras) == 1
    assert extras[0].local_path == "/galaxy/files/dataset_5_files"
    assert extras[0].remote_path == remote_extra
    # The primary input is recorded exactly once, not duplicated.
    assert len(manifest.staged_by_role(StagedFileRole.INPUT_DATASET)) == 1


def test_input_metadata_rewrite_records_and_prefixes():
    ce, manifest = _ce()
    ds = _FakeDataset("/galaxy/files/dataset_5.dat")

    remote = ce.input_metadata_rewrite(ds, "/galaxy/meta/metadata_bam.dat")

    assert remote == "/work/jobs/42-0/staged/inputs/metadata_metadata_bam.dat"
    meta = manifest.staged_by_role(StagedFileRole.INPUT_METADATA)
    assert len(meta) == 1
    assert meta[0].local_path == "/galaxy/meta/metadata_bam.dat"
    assert meta[0].dataset_id == 5


def test_input_metadata_rewrite_noop_for_empty_value():
    ce, manifest = _ce()
    ds = _FakeDataset("/galaxy/files/dataset_5.dat")
    assert ce.input_metadata_rewrite(ds, "") is None
    assert manifest.staged_by_role(StagedFileRole.INPUT_METADATA) == []


def test_unstructured_path_rewrite_stages_real_file(tmp_path):
    ce, manifest = _ce()
    loc = tmp_path / "ref.loc"
    loc.write_text("data")

    remote = ce.unstructured_path_rewrite(str(loc))

    assert remote.startswith("/work/jobs/42-0/staged/unstructured/")
    assert remote.endswith("_ref.loc")
    staged = manifest.staged_by_role(StagedFileRole.UNSTRUCTURED)
    assert len(staged) == 1
    # Unstructured refs source from the staging system, not the dataset store.
    assert staged[0].tapis_source_url.startswith("tapis://stage/")


def test_unstructured_path_rewrite_noop_for_non_path():
    ce, manifest = _ce()
    assert ce.unstructured_path_rewrite("hg38") is None
    assert ce.unstructured_path_rewrite("/no/such/file/here") is None
    assert manifest.staged_by_role(StagedFileRole.UNSTRUCTURED) == []


def test_output_rewrites_map_to_outputs_dir_without_staging():
    ce, manifest = _ce()
    ds = _FakeDataset("/galaxy/files/dataset_9.dat")

    out = ce.output_path_rewrite(ds)
    out_extra = ce.output_extra_files_rewrite(ds)

    assert out == "/work/jobs/42-0/job/outputs/dataset_9.dat"
    assert out_extra == "/work/jobs/42-0/job/outputs/dataset_9_files"
    # Outputs are produced remotely, never staged in -- nothing recorded.
    assert manifest.staged_files == []


def test_directory_accessors_return_layout_paths():
    layout = _layout()
    ce = TapisComputeEnvironment(_FakeJobWrapper(), _manifest(), layout)

    assert ce.working_directory() == layout.working_dir
    assert ce.config_directory() == layout.configs_dir
    assert ce.env_config_directory() == layout.configs_dir
    assert ce.tool_directory() == layout.tools_dir
    assert ce.new_file_path() == layout.working_dir
    assert ce.sep() == layout.sep
    assert ce.version_path() == "/work/jobs/42-0/job/outputs/COMMAND_VERSION"
    assert ce.output_names() == ["dataset_9.dat"]
    assert ce.galaxy_url() == "https://galaxy.example/"
    assert ce.get_file_sources_dict() == {"sources": []}
    # home/tmp targets are None on the fake tool -> HOME/tmp not set.
    assert ce.home_directory() is None
    assert ce.tmp_directory() is None


def test_tmp_and_home_target_resolution():
    layout = _layout()
    jw = _FakeJobWrapper()
    jw.tmp_target = "job_tmp"
    jw.home_target = "job_home"
    ce = TapisComputeEnvironment(jw, _manifest(), layout)
    assert ce.tmp_directory() == layout.tmp_dir
    assert ce.home_directory() == layout.home_dir

    jw.home_target = "pwd"
    assert ce.home_directory() == "/work/jobs/42-0/job/working/working"
