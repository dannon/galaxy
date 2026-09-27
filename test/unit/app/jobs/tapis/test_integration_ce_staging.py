"""End-to-end drift guard: the REAL ComputeEnvironment feeds the REAL Stager.

The runner's own dry_run test fakes both the ComputeEnvironment and the Stager,
so its "fileInputs derive from the manifest" assertion is tautological (the fake
Stager echoes the manifest 1:1). This test closes that gap for the load-bearing
half of the manifest-first invariant: it drives the *real* TapisComputeEnvironment
to record staged files into a *real* manifest, then runs the *real*
Stager.build_file_inputs over it and asserts the fileInputs are genuinely derived
from what the CE recorded -- and that every target path is remote (under the
RemoteLayout), which no faked test checks.

The "every command-line path is a manifest remote_path" half of the design's
Phase-1 property test still requires driving build_command with a real tool and is
tracked as remaining work.
"""

import types
from typing import Any

from galaxy.jobs.runners.util.tapis.compute_environment import TapisComputeEnvironment
from galaxy.jobs.runners.util.tapis.manifest import (
    RemoteLayout,
    StagedFile,
    StagedFileRole,
    TapisJobManifest,
)
from galaxy.jobs.runners.util.tapis.staging import Stager


def _layout() -> RemoteLayout:
    root = "/scratch/user1/galaxy/42-0"
    return RemoteLayout(
        job_dir=f"{root}/job",
        staged_dir=f"{root}/staged",
        working_dir=f"{root}/job/working",
        outputs_dir=f"{root}/job/outputs",
        metadata_dir=f"{root}/job/metadata",
        configs_dir=f"{root}/staged/configs",
        tools_dir=f"{root}/staged/tool_files",
        tmp_dir=f"{root}/staged/tmp",
        home_dir=f"{root}/staged/home",
    )


def _manifest(layout: RemoteLayout) -> TapisJobManifest:
    return TapisJobManifest(
        galaxy_job_id=42,
        attempt=0,
        tapis_tenant="cwic",
        tapis_username="user1",
        exec_system_id="ls6",
        staging_system_id="stage",
        dataset_store_system_id="store",
        archive_system_id="store",
        archive_system_dir="/arch/42-0",
        remote=layout,
    )


class _FakeDataset:
    def __init__(self, path, ds_id, uuid, os_id="os1"):
        self._path = path
        self.extra_files_path = f"{path[:-4]}_files"
        self.dataset = types.SimpleNamespace(id=ds_id, uuid=uuid, object_store_id=os_id)
        self.dataset_id = ds_id

    def get_file_name(self, sync_cache=True):
        return self._path


class _FakeJobIO:
    file_sources_dict: dict[str, Any] = {"sources": []}

    def get_output_basenames(self):
        return []


class _FakeJobWrapper:
    home_target = None
    tmp_target = None

    def __init__(self):
        self.job_io = _FakeJobIO()

    def get_destination_configuration(self, key, default=None):
        return "https://galaxy.example/"


def test_real_ce_recorded_inputs_back_every_real_fileinput(tmp_path):
    layout = _layout()
    manifest = _manifest(layout)
    ce = TapisComputeEnvironment(_FakeJobWrapper(), manifest, layout)

    # Real CE records real staged files (two dataset inputs + an extra-files dir).
    ce.input_path_rewrite(_FakeDataset("/galaxy/files/dataset_5.dat", 5, "uuid-5"))
    ce.input_path_rewrite(_FakeDataset("/galaxy/files/dataset_6.dat", 6, "uuid-6"))
    ce.input_extra_files_rewrite(_FakeDataset("/galaxy/files/dataset_7.dat", 7, "uuid-7"))
    # A control file the runner's seal step would add (upload-as-user role).
    manifest.add_staged_file(
        StagedFile(
            role=StagedFileRole.WRAPPER,
            local_path=str(tmp_path / "galaxy_42.sh"),
            tapis_source_url=f"tapis://stage{layout.staged_dir}/galaxy_42.sh",
            remote_path=f"{layout.staged_dir}/galaxy_42.sh",
        )
    )

    # The REAL Stager derives fileInputs (build_file_inputs touches no network).
    stager = Stager(object(), state_dir=str(tmp_path / "grants"))
    file_inputs = stager.build_file_inputs(manifest)

    # 1) Real derivation, not a fake echo: one fileInput per staged file, and the
    #    (sourceUrl, targetPath) set equals what the CE + seal actually recorded.
    assert len(file_inputs) == len(manifest.staged_files) >= 4
    root = layout.input_root.rstrip("/")
    got = {(fi["sourceUrl"], fi["targetPath"]) for fi in file_inputs}
    want = {(sf.tapis_source_url, sf.remote_path[len(root) + 1 :]) for sf in manifest.staged_files}
    assert got == want

    # 2) Exact shape -- only sourceUrl/targetPath. Catches the drift where a fake
    #    Stager added a spurious "name" key the real one never emits.
    for fi in file_inputs:
        assert set(fi.keys()) == {"sourceUrl", "targetPath"}

    # 3) Every target path is REMOTE: under the job's RemoteLayout, never a
    #    Galaxy-local path. This is the assertion no faked test makes.
    for fi in file_inputs:
        # targetPath is RELATIVE to execSystemInputDir -- Tapis concatenates
        # rootDir + execSystemInputDir + targetPath, so an absolute path here
        # double-nests every staged file.
        assert not fi["targetPath"].startswith("/"), fi["targetPath"]

    # 4) And the CE recorded the dataset provenance (so staging can grant per-path).
    #    input_extra_files_rewrite also records its primary dataset (7), so the
    #    INPUT_DATASET set is {5, 6, 7} -- the extra-files rewrite pulls the
    #    primary path in too.
    ds_inputs = manifest.staged_by_role(StagedFileRole.INPUT_DATASET)
    assert {s.dataset_id for s in ds_inputs} == {5, 6, 7}
    assert all(s.remote_path.startswith(layout.staged_dir) for s in ds_inputs)
