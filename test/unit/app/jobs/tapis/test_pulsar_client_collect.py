"""Pulsar-over-Tapis client: output collection, kill, clean and resubmission safety."""

import pytest
from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.staging.down import finish_job as pulsar_finish_job
from pulsar.client.staging.models import (
    ClientOutputs,
    PulsarOutputs,
)

from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.pulsar_client import (
    PulsarOutputNotFound,
    TapisIdentity,
    TapisPulsarClientManager,
)

JOBS_DIRECTORY = "/scratch/07/alice/galaxy/pulsar"
JOB_ID = "42"
JOB_DIR = f"{JOBS_DIRECTORY}/{JOB_ID}"
SYSTEM = "dbaker-ls6"
TAPIS_UUID = "0b1e5d6c-1111-2222-3333-444455556666-007"
TOKEN = "SENTINEL_TOKEN"


class FakeTapisClient:
    def __init__(self, files=None, delete_error=None, download_error=None):
        self.files = files or {}
        self.delete_error = delete_error
        self.download_error = download_error
        self.calls = []
        self.tokens = set()

    def files_download_to(self, system_id, path, local_path, *, token):
        self.tokens.add(token)
        self.calls.append(("download", system_id, path))
        if self.download_error:
            raise self.download_error
        if path not in self.files:
            raise TapisApiError(404, "file not found")
        with open(local_path, "wb") as fh:
            fh.write(self.files[path])

    def files_delete(self, system_id, path, *, token):
        self.tokens.add(token)
        self.calls.append(("delete", system_id, path))
        if self.delete_error:
            raise self.delete_error

    def files_mkdir(self, system_id, path, *, token):
        self.calls.append(("mkdir", system_id, path))

    def files_upload(self, system_id, path, content, *, token):
        self.calls.append(("upload", system_id, path))

    def files_upload_from(self, system_id, path, local_path, *, token):
        self.calls.append(("upload", system_id, path))

    def cancel_job(self, uuid, *, token):
        self.tokens.add(token)
        self.calls.append(("cancel", uuid))


def _client(tapis=None, external_id=TAPIS_UUID, **params):
    tapis = tapis or FakeTapisClient()
    destination = {"exec_system_id": SYSTEM, **params}
    identity = TapisIdentity(username="alice", token=TOKEN, jobs_directory=JOBS_DIRECTORY)
    client = TapisPulsarClientManager(tapis).get_client(destination, JOB_ID, identity=identity, external_id=external_id)
    return tapis, client


def test_fetch_output_primary_name_none(tmp_path):
    tapis, client = _client(FakeTapisClient({f"{JOB_DIR}/outputs/dataset_7.dat": b"ACGT\n"}))
    local = tmp_path / "files" / "dataset_7.dat"

    client.fetch_output(str(local), None, str(tmp_path), "transfer", "output")

    assert local.read_bytes() == b"ACGT\n"
    assert tapis.calls == [("download", SYSTEM, f"{JOB_DIR}/outputs/dataset_7.dat")]
    assert tapis.tokens == {TOKEN}


@pytest.mark.parametrize(
    "output_type,name,remote",
    [
        ("output", "dataset_7.dat", "outputs/dataset_7.dat"),
        ("output", "dataset_7_files/sub/extra.txt", "outputs/dataset_7_files/sub/extra.txt"),
        ("output_workdir", "work.txt", "working/work.txt"),
        ("output_metadata", "metadata_out.json", "metadata/metadata_out.json"),
    ],
)
def test_fetch_output_types(tmp_path, output_type, name, remote):
    tapis, client = _client(FakeTapisClient({f"{JOB_DIR}/{remote}": b"data"}))
    local = tmp_path / "local.out"

    client.fetch_output(str(local), name, str(tmp_path), "transfer", output_type)

    assert local.read_bytes() == b"data"
    assert tapis.calls == [("download", SYSTEM, f"{JOB_DIR}/{remote}")]


@pytest.mark.parametrize("name", ["../x", "/etc/passwd", "sub/../../x"])
def test_fetch_output_rejects_traversal(tmp_path, name):
    tapis, client = _client()

    with pytest.raises(ValueError, match="outside"):
        client.fetch_output(str(tmp_path / "x"), name, str(tmp_path), "transfer", "output")

    assert tapis.calls == []


def test_fetch_output_missing_raises_not_found(tmp_path):
    _, client = _client()

    with pytest.raises(PulsarOutputNotFound) as excinfo:
        client.fetch_output(str(tmp_path / "x"), "gone.dat", str(tmp_path), "transfer", "output")

    assert not isinstance(excinfo.value, OSError)


def test_fetch_output_transient_is_transport_error(tmp_path):
    _, client = _client(FakeTapisClient(download_error=TapisTransientError(503, "unavailable")))

    with pytest.raises(PulsarClientTransportError):
        client.fetch_output(str(tmp_path / "x"), "a.dat", str(tmp_path), "transfer", "output")


def _collect_work_dir_output(tmp_path, tapis, client):
    """Run Pulsar's own output collection for one from_work_dir output, as Galaxy's finish_job does."""
    local = tmp_path / "outputs" / "dataset_8.dat"
    client_outputs = ClientOutputs(
        working_directory=str(tmp_path / "working"),
        output_files=[str(local)],
        work_dir_outputs=[(str(tmp_path / "working" / "out.txt"), str(local))],
        metadata_directory=str(tmp_path / "metadata"),
        job_directory=str(tmp_path),
    )
    full_status = {"status": "complete", "returncode": 0, "outputs_directory_contents": []}
    return pulsar_finish_job(
        client=client,
        cleanup_job="onsuccess",
        job_completed_normally=True,
        client_outputs=client_outputs,
        pulsar_outputs=PulsarOutputs.from_status_response(full_status),
    )


@pytest.mark.parametrize("status", [400, 403, 0])
def test_work_dir_output_fetch_error_fails_collection(tmp_path, status):
    # A missing work-dir output is tolerated, so anything else must not look like one.
    tapis, client = _client(FakeTapisClient(download_error=TapisApiError(status, "refused")))

    failures = _collect_work_dir_output(tmp_path, tapis, client)

    assert failures
    assert ("download", SYSTEM, f"{JOB_DIR}/working/out.txt") in tapis.calls
    # The remote copy is all there is, so it stays.
    assert not [call for call in tapis.calls if call[0] == "delete"]


def test_missing_work_dir_output_is_tolerated(tmp_path):
    tapis, client = _client()

    failures = _collect_work_dir_output(tmp_path, tapis, client)

    assert failures == []
    assert ("delete", SYSTEM, JOB_DIR) in tapis.calls


def test_kill_and_clean():
    tapis, client = _client()

    client.kill()
    client.clean()

    assert tapis.calls == [("cancel", TAPIS_UUID), ("delete", SYSTEM, JOB_DIR)]
    assert tapis.tokens == {TOKEN}


def test_kill_without_external_id_is_a_noop():
    tapis, client = _client(external_id=None)

    client.kill()

    assert tapis.calls == []


def test_clean_transient_is_transport_error():
    _, client = _client(FakeTapisClient(delete_error=TapisTransientError(429, "slow down")))

    with pytest.raises(PulsarClientTransportError):
        client.clean()


def test_clean_records_success():
    tapis, client = _client(FakeTapisClient(delete_error=TapisTransientError(503, "unavailable")))
    with pytest.raises(PulsarClientTransportError):
        client.clean()
    assert not client._clean_succeeded

    tapis.delete_error = None
    client.clean()

    assert client._clean_succeeded


@pytest.mark.parametrize("resubmission_count", [0, 1])
def test_attempt_without_prior_clean_cleans_before_staging(tmp_path, resubmission_count):
    # Even a first attempt: a reset Galaxy database reuses job ids, and the far side
    # ignores a launch into a directory that already holds a final status.
    tapis, client = _client(resubmission_count=resubmission_count)

    client.put_file(str(tmp_path / "a.json"), "config", contents="x")

    assert tapis.calls[0] == ("delete", SYSTEM, JOB_DIR)
    assert [c[0] for c in tapis.calls[1:3]] == ["mkdir", "mkdir"]
    assert client._clean_succeeded


def test_resubmit_after_successful_clean_does_not_clean_again(tmp_path):
    tapis, client = _client(resubmission_count=2)
    client.clean()

    client.put_file(str(tmp_path / "a.json"), "config", contents="x")

    assert [c for c in tapis.calls if c[0] == "delete"] == [("delete", SYSTEM, JOB_DIR)]


@pytest.mark.parametrize(
    "error,expected",
    [(TapisTransientError(503, "unavailable"), PulsarClientTransportError), (TapisApiError(403, "no"), TapisApiError)],
)
@pytest.mark.parametrize("resubmission_count", [0, 1])
def test_clean_failure_propagates_from_put_file(tmp_path, error, expected, resubmission_count):
    tapis, client = _client(FakeTapisClient(delete_error=error), resubmission_count=resubmission_count)

    with pytest.raises(expected):
        client.put_file(str(tmp_path / "a.json"), "config", contents="x")

    assert [c[0] for c in tapis.calls] == ["delete"]
