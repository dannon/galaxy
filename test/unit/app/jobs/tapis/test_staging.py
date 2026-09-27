"""Unit tests for galaxy.jobs.runners.util.tapis.staging -- no Galaxy, no network."""

from __future__ import annotations

import pytest

from galaxy.jobs.runners.util.tapis.manifest import (
    RemoteLayout,
    StagedFile,
    StagedFileRole,
    TapisJobManifest,
)
from galaxy.jobs.runners.util.tapis.staging import (
    parse_tapis_url,
    Stager,
)
from galaxy.jobs.runners.util.tapis.tokens import (
    ServiceTapisToken,
    UserTapisToken,
)

STAGING_SYSTEM = "cwic-staging"
STORE_SYSTEM = "cwic-store"
USERNAME = "alice"


class FakeTapisClient:
    """Records mutating calls; returns canned permissions/listings."""

    def __init__(self, perms: dict[tuple[str, str, str], str] | None = None):
        self.uploads: list[tuple[str, str, bytes, str]] = []
        self.mkdirs: list[tuple[str, str, str]] = []
        self.grants: list[tuple[str, str, str, str, str]] = []
        self.revokes: list[tuple[str, str, str, str]] = []
        self.perm_queries: list[tuple[str, str, str]] = []
        self._perms = perms or {}

    def files_mkdir(self, system_id: str, path: str, *, token: str) -> None:
        self.mkdirs.append((system_id, path, token))

    def files_upload(self, system_id: str, path: str, content: bytes, *, token: str) -> None:
        self.uploads.append((system_id, path, content, token))

    def get_file_permission(self, system_id: str, path: str, username: str, *, token: str) -> str | None:
        self.perm_queries.append((system_id, path, username))
        return self._perms.get((system_id, path, username))

    def grant_file_permission(self, system_id: str, path: str, username: str, permission: str, *, token: str) -> None:
        self.grants.append((system_id, path, username, permission, token))

    def revoke_file_permission(self, system_id: str, path: str, username: str, *, token: str) -> None:
        self.revokes.append((system_id, path, username, token))


def _layout() -> RemoteLayout:
    root = "/scratch/alice/1-0"
    return RemoteLayout(
        job_dir=f"{root}/job",
        staged_dir=f"{root}/staged",
        working_dir=f"{root}/job/working",
        outputs_dir=f"{root}/job/outputs",
        metadata_dir=f"{root}/job/metadata",
        configs_dir=f"{root}/staged/configs",
        tools_dir=f"{root}/staged/tools",
        tmp_dir=f"{root}/staged/tmp",
    )


def make_manifest(
    *,
    job_id: int = 1,
    attempt: int = 0,
    staged: list[StagedFile] | None = None,
    username: str = USERNAME,
) -> TapisJobManifest:
    return TapisJobManifest(
        galaxy_job_id=job_id,
        attempt=attempt,
        tapis_tenant="cwic",
        tapis_username=username,
        exec_system_id="cwic-exec",
        staging_system_id=STAGING_SYSTEM,
        dataset_store_system_id=STORE_SYSTEM,
        archive_system_id=STORE_SYSTEM,
        archive_system_dir="archives/1-0",
        remote=_layout(),
        staged_files=staged or [],
    )


def control_file(tmp_path, name: str, content: bytes, role=StagedFileRole.CONFIG_FILE) -> StagedFile:
    local = tmp_path / name
    local.write_bytes(content)
    return StagedFile(
        role=role,
        local_path=str(local),
        tapis_source_url=f"tapis://{STAGING_SYSTEM}/staging/alice/1-0/{name}",
        remote_path=f"/scratch/alice/1-0/staged/{name}",
    )


def dataset_file(path: str = "datasets/000/dataset_5.dat", dataset_id: int = 5) -> StagedFile:
    return StagedFile(
        role=StagedFileRole.INPUT_DATASET,
        local_path=f"/galaxy/db/{path}",
        tapis_source_url=f"tapis://{STORE_SYSTEM}/{path}",
        remote_path=f"/scratch/alice/1-0/staged/inputs/dataset_{dataset_id}.dat",
        dataset_id=dataset_id,
    )


def user_token() -> UserTapisToken:
    return UserTapisToken(access_token="user-tok", tapis_username=USERNAME)


def service_token() -> ServiceTapisToken:
    return ServiceTapisToken(access_token="svc-tok")


# -- parse_tapis_url ----------------------------------------------------


def test_parse_tapis_url_splits_system_and_path():
    assert parse_tapis_url("tapis://sys/a/b/c.dat") == ("sys", "a/b/c.dat")


def test_parse_tapis_url_rejects_non_tapis():
    with pytest.raises(ValueError):
        parse_tapis_url("https://sys/a")


# -- build_file_inputs --------------------------------------------------


def test_build_file_inputs_shape(tmp_path):
    staged = [control_file(tmp_path, "galaxy_1.sh", b"#!/bin/sh\n"), dataset_file()]
    manifest = make_manifest(staged=staged)
    fi = Stager(FakeTapisClient()).build_file_inputs(manifest)
    assert fi == [
        {
            "sourceUrl": "tapis://cwic-staging/staging/alice/1-0/galaxy_1.sh",
            "targetPath": "galaxy_1.sh",
        },
        {
            "sourceUrl": "tapis://cwic-store/datasets/000/dataset_5.dat",
            "targetPath": "inputs/dataset_5.dat",
        },
    ]
    assert all(set(e) == {"sourceUrl", "targetPath"} for e in fi)


# -- stage_control_files ------------------------------------------------


def test_stage_control_files_uploads_as_user_to_parsed_paths(tmp_path):
    wrapper = control_file(tmp_path, "galaxy_1.sh", b"#!/bin/sh\necho hi\n", role=StagedFileRole.WRAPPER)
    conf = control_file(tmp_path, "cfg.json", b'{"k": 1}', role=StagedFileRole.CONFIG_FILE)
    staged = [wrapper, conf, dataset_file()]
    manifest = make_manifest(staged=staged)
    client = FakeTapisClient()

    Stager(client).stage_control_files(manifest, user_token())

    # Both control files uploaded, the dataset was not.
    assert len(client.uploads) == 2
    uploaded = {(sys, path): (content, tok) for sys, path, content, tok in client.uploads}
    assert uploaded[(STAGING_SYSTEM, "staging/alice/1-0/galaxy_1.sh")] == (b"#!/bin/sh\necho hi\n", "user-tok")
    assert uploaded[(STAGING_SYSTEM, "staging/alice/1-0/cfg.json")] == (b'{"k": 1}', "user-tok")
    # Uploads use the USER token, and the store dataset is untouched.
    assert all(sys == STAGING_SYSTEM for sys, _, _, _ in client.uploads)
    # Parent dir ensured once per unique dir.
    assert (STAGING_SYSTEM, "staging/alice/1-0", "user-tok") in client.mkdirs


# -- grant lifecycle: lease policy --------------------------------------


def test_lease_grant_records_prior_state_and_grants_when_absent(tmp_path):
    client = FakeTapisClient()  # no pre-existing permission
    manifest = make_manifest(staged=[dataset_file()])

    Stager(client, state_dir=str(tmp_path)).grant_dataset_paths(manifest, service_token())

    assert client.grants == [(STORE_SYSTEM, "datasets/000/dataset_5.dat", USERNAME, "READ", "svc-tok")]
    assert len(manifest.grant_leases) == 1
    lease = manifest.grant_leases[0]
    assert lease.prior_state is None
    assert lease.tapis_username == USERNAME
    assert lease.acquired_by_job == 1


def test_lease_refcount_prevents_premature_revoke(tmp_path):
    # Two jobs (A, B) reference the same dataset via a shared ledger. One release
    # must NOT drop the grant the other still depends on -- the concurrency race.
    client = FakeTapisClient()
    stager = Stager(client, state_dir=str(tmp_path))
    ds = "datasets/000/dataset_5.dat"

    manifest_a = make_manifest(job_id=1, staged=[dataset_file()])
    manifest_b = make_manifest(job_id=2, staged=[dataset_file()])

    stager.grant_dataset_paths(manifest_a, service_token())
    stager.grant_dataset_paths(manifest_b, service_token())
    # Second acquire reuses the ledger entry -- grant issued exactly once.
    assert client.grants == [(STORE_SYSTEM, ds, USERNAME, "READ", "svc-tok")]

    stager.release_dataset_paths(manifest_a, service_token())
    assert client.revokes == []  # B still holds it

    stager.release_dataset_paths(manifest_b, service_token())
    assert client.revokes == [(STORE_SYSTEM, ds, USERNAME, "svc-tok")]  # last holder revokes


def test_lease_preexisting_grant_is_never_revoked(tmp_path):
    ds = "datasets/000/dataset_5.dat"
    client = FakeTapisClient(perms={(STORE_SYSTEM, ds, USERNAME): "READ"})
    stager = Stager(client, state_dir=str(tmp_path))
    manifest = make_manifest(staged=[dataset_file()])

    stager.grant_dataset_paths(manifest, service_token())
    assert client.grants == []  # we did not create it
    assert manifest.grant_leases[0].prior_state == "READ"

    stager.release_dataset_paths(manifest, service_token())
    assert client.revokes == []  # restore prior state = leave it alone


def test_lease_dedups_repeated_dataset(tmp_path):
    client = FakeTapisClient()
    stager = Stager(client, state_dir=str(tmp_path))
    # Same source referenced twice (different remote target names).
    ds = dataset_file()
    dup = dataset_file()
    dup.remote_path = "/scratch/alice/1-0/inputs/dataset_5_again.dat"
    manifest = make_manifest(staged=[ds, dup])

    stager.grant_dataset_paths(manifest, service_token())
    assert len(client.grants) == 1
    assert len(manifest.grant_leases) == 1


# -- grant lifecycle: persistent policy ---------------------------------


def test_persistent_grants_once_and_never_revokes(tmp_path):
    client = FakeTapisClient()
    stager = Stager(client, grant_policy="persistent", state_dir=str(tmp_path))
    manifest = make_manifest(staged=[dataset_file()])

    stager.grant_dataset_paths(manifest, service_token())
    assert len(client.grants) == 1
    assert manifest.grant_leases[0].prior_state is None

    stager.release_dataset_paths(manifest, service_token())
    assert client.revokes == []


def test_persistent_skips_grant_when_permission_exists(tmp_path):
    ds = "datasets/000/dataset_5.dat"
    client = FakeTapisClient(perms={(STORE_SYSTEM, ds, USERNAME): "MODIFY"})
    stager = Stager(client, grant_policy="persistent", state_dir=str(tmp_path))
    manifest = make_manifest(staged=[dataset_file()])

    stager.grant_dataset_paths(manifest, service_token())
    assert client.grants == []
    assert client.revokes == []


def test_invalid_grant_policy_rejected():
    with pytest.raises(ValueError):
        Stager(FakeTapisClient(), grant_policy="bogus")


def test_build_file_inputs_targetpath_is_never_absolute(tmp_path):
    """Regression: Tapis concatenates rootDir + execSystemInputDir + targetPath.

    An absolute targetPath double-nests every staged file under the job dir, and
    every command-line path then points at a file that does not exist. This broke
    100% of jobs before the staged/ layout split.
    """
    staged = [control_file(tmp_path, "galaxy_1.sh", b"#!/bin/sh\n"), dataset_file()]
    manifest = make_manifest(staged=staged)
    for entry in Stager(FakeTapisClient()).build_file_inputs(manifest):
        assert not entry["targetPath"].startswith("/")
        assert ".." not in entry["targetPath"].split("/")


def test_build_file_inputs_rejects_a_file_outside_the_input_root(tmp_path):
    """A staged file outside execSystemInputDir cannot be expressed as a
    targetPath (Tapis rejects ".." and clamps under rootDir), so fail loudly at
    queue time instead of silently mis-staging it."""
    from galaxy.jobs.runners.util.tapis.manifest import (
        StagedFile,
        StagedFileRole,
    )

    manifest = make_manifest(staged=[])
    manifest.add_staged_file(
        StagedFile(
            role=StagedFileRole.WRAPPER,
            local_path=str(tmp_path / "w.sh"),
            tapis_source_url="tapis://cwic-staging/elsewhere/w.sh",
            remote_path="/somewhere/else/w.sh",
        )
    )
    with pytest.raises(ValueError, match="outside the Tapis input root"):
        Stager(FakeTapisClient()).build_file_inputs(manifest)


def test_unstructured_loc_file_is_uploaded_like_any_control_file(tmp_path):
    # loc-file / tool-data references are Galaxy-local files the command line
    # points at. If they are named in fileInputs but never uploaded, the job
    # fails resolving a remote path that was never created.
    loc = control_file(tmp_path, "bowtie_indices.loc", b"hg38\t/data/hg38\n", role=StagedFileRole.UNSTRUCTURED)
    manifest = make_manifest(staged=[loc, dataset_file()])
    client = FakeTapisClient()

    Stager(client).stage_control_files(manifest, user_token())

    uploaded = {path for _, path, _, _ in client.uploads}
    assert "staging/alice/1-0/bowtie_indices.loc" in uploaded
