"""Unit tests for galaxy.jobs.runners.util.tapis.outputs -- no Galaxy, no network."""

from __future__ import annotations

from galaxy.jobs.runners.util.tapis.manifest import (
    ExpectedOutput,
    ExpectedOutputKind,
    RemoteLayout,
    TapisJobManifest,
)
from galaxy.jobs.runners.util.tapis.outputs import OutputReconstructor

STORE_SYSTEM = "cwic-store"
ARCHIVE_DIR = "archives/1-0"


class FakeJobWrapper:
    def __init__(self, working_directory: str, id_tag: str = "1"):
        self.working_directory = working_directory
        self._id_tag = id_tag

    def get_id_tag(self) -> str:
        return self._id_tag


class FakeArchiveClient:
    """Serves a canned archive tree via per-path listings + content downloads."""

    def __init__(self, tree: dict[str, list[dict]]):
        # tree maps a listing path -> its immediate children entries.
        self._tree = tree
        self.downloads: list[str] = []

    def files_list(self, system_id: str, path: str, *, token: str) -> list[dict]:
        return self._tree.get(path, [])

    def files_download(self, system_id: str, path: str, *, token: str) -> bytes:
        self.downloads.append(path)
        return f"CONTENT:{path}".encode()


def _entry(name: str, is_dir: bool = False) -> dict:
    return {"name": name, "type": "dir" if is_dir else "file"}


def _layout(root: str) -> RemoteLayout:
    return RemoteLayout(
        job_dir=root,
        working_dir=f"{root}/working",
        configs_dir=f"{root}/configs",
        tools_dir=f"{root}/tools",
        outputs_dir=f"{root}/outputs",
        metadata_dir=f"{root}/metadata",
        tmp_dir=f"{root}/tmp",
    )


def make_manifest() -> TapisJobManifest:
    return TapisJobManifest(
        galaxy_job_id=1,
        attempt=0,
        tapis_tenant="cwic",
        tapis_username="alice",
        exec_system_id="cwic-exec",
        staging_system_id="cwic-staging",
        dataset_store_system_id=STORE_SYSTEM,
        archive_system_id=STORE_SYSTEM,
        archive_system_dir=ARCHIVE_DIR,
        remote=_layout("/scratch/alice/1-0"),
    )


def _archive_tree() -> dict[str, list[dict]]:
    # Note: the tool wrote tool_stdout but NOT tool_stderr, and galaxy_1.o but
    # NOT galaxy_1.e -- reconstruct must synthesize the missing fixed files.
    return {
        ARCHIVE_DIR: [
            _entry("outputs", is_dir=True),
            _entry("working", is_dir=True),
            _entry("galaxy_1.ec"),
            _entry("galaxy_1.o"),
        ],
        f"{ARCHIVE_DIR}/outputs": [
            _entry("tool_stdout"),
            _entry("dataset_1.dat"),
            _entry("dataset_7_files", is_dir=True),
        ],
        f"{ARCHIVE_DIR}/outputs/dataset_7_files": [
            _entry("extra.txt"),
        ],
        f"{ARCHIVE_DIR}/working": [
            _entry("discovered_split_1.bed"),
        ],
    }


def test_reconstruct_mirrors_archive_and_fills_fixed_files(tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    manifest = make_manifest()
    client = FakeArchiveClient(_archive_tree())

    OutputReconstructor(client).reconstruct(manifest, FakeJobWrapper(str(job_dir)), token="svc-tok")

    # Mirrored files land at the same relative paths, with archived content.
    assert (job_dir / "outputs" / "tool_stdout").read_bytes() == b"CONTENT:archives/1-0/outputs/tool_stdout"
    assert (job_dir / "outputs" / "dataset_1.dat").exists()
    assert (job_dir / "galaxy_1.ec").exists()
    assert (job_dir / "galaxy_1.o").exists()
    # Discovered output recovered from the working subtree.
    assert (job_dir / "working" / "discovered_split_1.bed").exists()
    # Extra-files tree restored under its exact dataset name.
    assert (job_dir / "outputs" / "dataset_7_files" / "extra.txt").exists()

    # Fixed files the tool never wrote are synthesized empty so finish won't fail.
    assert (job_dir / "galaxy_1.e").exists()
    assert (job_dir / "galaxy_1.e").read_bytes() == b""
    assert (job_dir / "outputs" / "tool_stderr").exists()
    assert (job_dir / "outputs" / "tool_stderr").read_bytes() == b""
    # An archived .ec is preserved as-is (not synthesized empty).
    assert (job_dir / "galaxy_1.ec").read_bytes() == b"CONTENT:archives/1-0/galaxy_1.ec"


def test_reconstruct_places_declared_output_at_false_path_without_pre_move(tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    objectstore = tmp_path / "objectstore"

    # outputs_to_working_directory OFF style: false_path == real object-store path,
    # distinct from the mirrored location under the job dir.
    false_path = objectstore / "000" / "dataset_1.dat"
    real_path = objectstore / "real" / "dataset_1.dat"

    manifest = make_manifest()
    manifest.add_expected_output(
        ExpectedOutput(
            kind=ExpectedOutputKind.DECLARED,
            remote_path_or_pattern="outputs/dataset_1.dat",
            galaxy_destination=str(false_path),
            dataset_id=1,
        )
    )
    client = FakeArchiveClient(_archive_tree())

    OutputReconstructor(client).reconstruct(manifest, FakeJobWrapper(str(job_dir)), token="svc-tok")

    # Declared output restored at its false_path (galaxy_destination)...
    assert false_path.read_bytes() == b"CONTENT:archives/1-0/outputs/dataset_1.dat"
    # ...and NOT pre-moved to real_path -- stock finish() owns that move.
    assert not real_path.exists()


def test_reconstruct_declared_output_already_in_mirror_is_left_in_place(tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()

    # outputs_to_working_directory ON style: false_path is the mirrored location.
    false_path = job_dir / "outputs" / "dataset_1.dat"
    manifest = make_manifest()
    manifest.add_expected_output(
        ExpectedOutput(
            kind=ExpectedOutputKind.DECLARED,
            remote_path_or_pattern="outputs/dataset_1.dat",
            galaxy_destination=str(false_path),
            dataset_id=1,
        )
    )
    client = FakeArchiveClient(_archive_tree())

    OutputReconstructor(client).reconstruct(manifest, FakeJobWrapper(str(job_dir)), token="svc-tok")

    assert false_path.read_bytes() == b"CONTENT:archives/1-0/outputs/dataset_1.dat"
    # Downloaded once via the mirror; no redundant re-fetch for the declared copy.
    assert client.downloads.count("archives/1-0/outputs/dataset_1.dat") == 1


def test_missing_exit_code_is_a_failure_not_a_synthesized_zero(tmp_path):
    # Galaxy reads a missing/empty .ec as exit 0, so an archive without one must
    # raise rather than let an infrastructure failure look like a clean run.
    import pytest

    from galaxy.jobs.runners.util.tapis.outputs import MissingExitCodeError

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    tree = _archive_tree()
    tree[ARCHIVE_DIR] = [e for e in tree[ARCHIVE_DIR] if e["name"] != "galaxy_1.ec"]

    with pytest.raises(MissingExitCodeError):
        OutputReconstructor(FakeArchiveClient(tree)).reconstruct(
            make_manifest(), FakeJobWrapper(str(job_dir)), token="svc-tok"
        )

    # And it must not have left a fabricated one behind.
    assert not (job_dir / "galaxy_1.ec").exists()


def test_missing_streams_are_still_synthesized(tmp_path):
    # Empty stdout/stderr are unremarkable; only the exit code is evidence.
    job_dir = tmp_path / "job"
    job_dir.mkdir()

    OutputReconstructor(FakeArchiveClient(_archive_tree())).reconstruct(
        make_manifest(), FakeJobWrapper(str(job_dir)), token="svc-tok"
    )

    assert (job_dir / "galaxy_1.e").exists()
    assert (job_dir / "outputs" / "tool_stderr").exists()
