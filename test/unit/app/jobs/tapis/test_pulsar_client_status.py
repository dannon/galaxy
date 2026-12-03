"""Pulsar-over-Tapis client: status mapping, completion reconciliation and transient errors."""

import json
import logging

import pytest
from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.staging.down import finish_job as pulsar_finish_job
from pulsar.client.staging.models import (
    ClientOutputs,
    PulsarOutputs,
)

from galaxy.jobs.runners.util.tapis import pulsar_remote
from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.pulsar_client import (
    tapis_to_pulsar_status,
    TapisIdentity,
    TapisPulsarClientManager,
)
from galaxy.jobs.runners.util.tapis.states import TapisJobStatus

JOBS_DIRECTORY = "/scratch/07/alice/galaxy/pulsar"
JOB_ID = "42"
CONTROL_DIR = f"{JOBS_DIRECTORY}/{JOB_ID}/_tapis"
FULL_STATUS_PATH = f"{CONTROL_DIR}/{pulsar_remote.FULL_STATUS_FILE}"
WRAPPER_ERROR_PATH = f"{CONTROL_DIR}/{pulsar_remote.WRAPPER_ERROR_FILE}"
SYSTEM = "dbaker-ls6"
TAPIS_UUID = "0b1e5d6c-1111-2222-3333-444455556666-007"
OTHER_UUID = "9f9f9f9f-aaaa-bbbb-cccc-ddddeeeeffff-007"
TOKEN = "SENTINEL_TOKEN"
LAST_MESSAGE = "Job failed: the scheduler reported NODE_FAIL"


def _not_found():
    return TapisApiError(404, "file not found")


class FakeTapisClient:
    def __init__(self, status="FINISHED", files=None, job=None, status_error=None, job_error=None):
        self.status = status
        # path -> bytes, or an exception to raise
        self.files = files or {}
        self.job = job if job is not None else {"lastMessage": LAST_MESSAGE}
        self.status_error = status_error
        self.job_error = job_error
        self.calls = []
        self.tokens = set()
        self.submit_error = None

    def get_status(self, uuid, *, token):
        self.tokens.add(token)
        self.calls.append(("get_status", uuid))
        if self.status_error:
            raise self.status_error
        return {"status": self.status, "condition": None}

    def get_job(self, uuid, *, token):
        self.tokens.add(token)
        self.calls.append(("get_job", uuid))
        if self.job_error:
            raise self.job_error
        return self.job

    def files_download(self, system_id, path, *, token):
        self.tokens.add(token)
        self.calls.append(("download", system_id, path))
        content = self.files.get(path, _not_found())
        if isinstance(content, Exception):
            raise content
        return content

    def files_delete(self, system_id, path, *, token):
        self.calls.append(("delete", system_id, path))

    def files_mkdir(self, system_id, path, *, token):
        self.calls.append(("mkdir", system_id, path))

    def files_upload(self, system_id, path, content, *, token):
        self.calls.append(("upload", system_id, path))

    def files_upload_from(self, system_id, path, local_path, *, token):
        self.calls.append(("upload", system_id, path))

    def submit_job(self, request, *, token):
        self.calls.append(("submit",))
        if self.submit_error:
            raise self.submit_error
        return {"uuid": TAPIS_UUID}


def _status_file(status="complete", uuid=TAPIS_UUID, **extra):
    body = {
        "job_id": JOB_ID,
        "status": status,
        "complete": "true",
        "returncode": 0,
        "stdout": "tool out",
        "stderr": "",
        "job_stdout": "",
        "job_stderr": "",
        "working_directory_contents": [],
        "outputs_directory_contents": ["dataset_7.dat"],
        "metadata_directory_contents": [],
        "job_directory_contents": [],
        "system_properties": {"separator": "/"},
        "pulsar_version": "0.16.2",
        **extra,
    }
    if uuid is not None:
        body["tapis_job_uuid"] = uuid
    return body


def _files(status_body=None, wrapper_error=None):
    files = {}
    if status_body is not None:
        files[FULL_STATUS_PATH] = status_body if isinstance(status_body, bytes) else json.dumps(status_body).encode()
    if wrapper_error is not None:
        files[WRAPPER_ERROR_PATH] = wrapper_error
    return files


def _client(tapis, external_id=TAPIS_UUID):
    manager = TapisPulsarClientManager(tapis)
    identity = TapisIdentity(username="alice", token=TOKEN, jobs_directory=JOBS_DIRECTORY)
    params = {"exec_system_id": SYSTEM, "app_id": "app", "app_version": "0.1", "pulsar_venv": "/venv"}
    return manager.get_client(params, JOB_ID, identity=identity, external_id=external_id)


def _assert_synthesized(full_status, *reason_parts):
    assert full_status["complete"] == "true"
    assert full_status["status"] == "failed"
    # Galaxy's finish path treats a None exit code as success.
    assert full_status["returncode"] == 1
    assert full_status["stdout"] == ""
    assert full_status["job_id"] == JOB_ID
    assert full_status["runner_state_message"]
    assert full_status["runner_state_message"] in full_status["stderr"]
    for part in reason_parts:
        assert part in full_status["stderr"]


@pytest.mark.parametrize("member", list(TapisJobStatus))
def test_status_mapping_covers_every_enum_member(member):
    assert tapis_to_pulsar_status(member) in {"queued", "running", "complete", "failed", "cancelled"}


def test_status_mapping_values():
    queued = [
        "PENDING",
        "PROCESSING_INPUTS",
        "STAGING_INPUTS",
        "STAGING_JOB",
        "SUBMITTING_JOB",
        "QUEUED",
        "BLOCKED",
        "PAUSED",
    ]
    for name in queued:
        assert tapis_to_pulsar_status(TapisJobStatus(name)) == "queued"
    assert tapis_to_pulsar_status(TapisJobStatus.RUNNING) == "running"
    assert tapis_to_pulsar_status(TapisJobStatus.ARCHIVING) == "running"
    assert tapis_to_pulsar_status(TapisJobStatus.FINISHED) == "complete"
    assert tapis_to_pulsar_status(TapisJobStatus.FAILED) == "failed"
    assert tapis_to_pulsar_status(TapisJobStatus.CANCELLED) == "cancelled"


@pytest.mark.parametrize(
    "tapis_status,expected",
    [("PENDING", "queued"), ("PAUSED", "queued"), ("RUNNING", "running"), ("CANCELLED", "cancelled")],
)
def test_non_reconciled_states_skip_status_file(tapis_status, expected):
    tapis = FakeTapisClient(status=tapis_status, files=_files(_status_file()))
    client = _client(tapis)

    assert client.get_status() == expected
    assert tapis.calls == [("get_status", TAPIS_UUID)]


def test_unknown_tapis_status_keeps_job_queued(caplog):
    caplog.set_level(logging.WARNING)
    tapis = FakeTapisClient(status="SOMETHING_NEW")

    assert _client(tapis).get_status() == "queued"
    assert "SOMETHING_NEW" in caplog.text


def test_finished_with_matching_complete_status_file():
    body = _status_file()
    tapis = FakeTapisClient(status="FINISHED", files=_files(body))
    client = _client(tapis)

    assert client.get_status() == "complete"
    calls = len(tapis.calls)
    assert client.full_status() == body
    # Galaxy asks for full_status right after get_status; the reconciled result is reused.
    assert len(tapis.calls) == calls


@pytest.mark.parametrize("tapis_status", ["FINISHED", "FAILED"])
def test_status_file_uuid_mismatch_fails(tapis_status):
    tapis = FakeTapisClient(status=tapis_status, files=_files(_status_file(uuid=OTHER_UUID)))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    _assert_synthesized(full_status, "status file is from another attempt", LAST_MESSAGE)
    assert LAST_MESSAGE in full_status["runner_state_message"]


def test_status_file_uuid_mismatch_without_last_message():
    tapis = FakeTapisClient(status="FINISHED", files=_files(_status_file(uuid=OTHER_UUID)), job={})
    client = _client(tapis)

    assert client.get_status() == "failed"
    assert client.full_status()["runner_state_message"] == "status file is from another attempt"


def test_failed_with_matching_status_file():
    body = _status_file(status="failed", returncode=1, stderr="tool exploded")
    tapis = FakeTapisClient(status="FAILED", files=_files(body))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    # The far side's own report stands; the reason is added to it.
    assert {key: value for key, value in full_status.items() if key not in ("stderr", "runner_state_message")} == {
        key: value for key, value in body.items() if key != "stderr"
    }
    assert full_status["stderr"].startswith("tool exploded\n")
    assert "Tapis job FAILED" in full_status["runner_state_message"]
    assert "'failed'" in full_status["runner_state_message"]
    assert full_status["runner_state_message"] in full_status["stderr"]


def test_finished_with_matching_but_incomplete_status_file_fails():
    body = _status_file(status="failed")
    tapis = FakeTapisClient(status="FINISHED", files=_files(body))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    assert "Tapis job FINISHED" in full_status["runner_state_message"]
    assert LAST_MESSAGE in full_status["runner_state_message"]


def test_status_file_stuck_before_complete_reports_the_wrapper_output():
    # A truncated launch file leaves Pulsar short of running the tool; the wrapper keeps the log.
    body = _status_file(status="preprocessing", returncode=None, stderr="")
    wrapper_error = b"--- submit.log (last 50 lines) ---\njson.decoder.JSONDecodeError: Unterminated string\n"
    tapis = FakeTapisClient(status="FAILED", files=_files(body, wrapper_error=wrapper_error))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    assert "'preprocessing'" in full_status["runner_state_message"]
    assert "JSONDecodeError" not in full_status["runner_state_message"]
    assert "JSONDecodeError: Unterminated string" in full_status["stderr"]


def test_status_file_reason_from_the_far_side_is_kept():
    body = _status_file(status="failed", runner_state_message="Pulsar could not stage inputs", stderr="boom")
    tapis = FakeTapisClient(status="FAILED", files=_files(body))
    client = _client(tapis)

    assert client.get_status() == "failed"
    assert client.full_status() == body


@pytest.mark.parametrize("tapis_status", ["FINISHED", "FAILED"])
def test_absent_status_file_uses_wrapper_error(tapis_status):
    wrapper_error = b"--- submit.log (last 50 lines) ---\nImportError: no module named pulsar\n"
    tapis = FakeTapisClient(status=tapis_status, files=_files(wrapper_error=wrapper_error))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    _assert_synthesized(full_status, "ImportError: no module named pulsar")
    # The job message stays one line; the wrapper output goes to stderr only.
    assert "without a Pulsar status file" in full_status["runner_state_message"]
    assert "ImportError" not in full_status["runner_state_message"]
    assert not any(call[0] == "get_job" for call in tapis.calls)


@pytest.mark.parametrize("tapis_status", ["FINISHED", "FAILED"])
def test_absent_status_file_and_wrapper_error_uses_last_message(tapis_status):
    tapis = FakeTapisClient(status=tapis_status)
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    _assert_synthesized(full_status, LAST_MESSAGE)
    assert LAST_MESSAGE in full_status["runner_state_message"]
    assert ("get_job", TAPIS_UUID) in tapis.calls


def test_cancelled_without_status_file_is_not_ok():
    # Cancelled outside Galaxy: Galaxy runs finish_job, which must not read this as success.
    tapis = FakeTapisClient(status="CANCELLED", job={"lastMessage": "Job cancelled by user alice"})
    client = _client(tapis)

    assert client.get_status() == "cancelled"
    full_status = _client(tapis).full_status()
    assert full_status["returncode"] is not None
    assert full_status["returncode"] != 0
    assert "Job cancelled by user alice" in full_status["runner_state_message"]
    assert "without a Pulsar status file" in full_status["runner_state_message"]


def test_cancelled_without_status_file_finishes_through_pulsar(tmp_path):
    # A cancelled job reaches Galaxy's finish_job, which hands this dict to Pulsar's
    # output collection; it must collect nothing rather than crash on missing listings.
    tapis = FakeTapisClient(status="CANCELLED", job={"lastMessage": "Job cancelled by user alice"})
    client = _client(tapis)
    full_status = client.full_status()
    working_directory = tmp_path / "working"
    client_outputs = ClientOutputs(
        working_directory=str(working_directory),
        output_files=[str(tmp_path / "outputs" / "dataset_7.dat"), str(tmp_path / "outputs" / "dataset_8.dat")],
        work_dir_outputs=[("out.txt", str(tmp_path / "outputs" / "dataset_8.dat"))],
        metadata_directory=str(tmp_path / "metadata"),
        job_directory=str(tmp_path),
    )

    failures = pulsar_finish_job(
        client=client,
        cleanup_job="never",
        job_completed_normally=True,
        client_outputs=client_outputs,
        pulsar_outputs=PulsarOutputs.from_status_response(full_status),
    )

    assert failures == []


@pytest.mark.parametrize("tapis_status", ["FINISHED", "FAILED"])
@pytest.mark.parametrize("failing_path", [FULL_STATUS_PATH, WRAPPER_ERROR_PATH, "get_job", "get_job_other_attempt"])
def test_transient_status_read_stays_watched(tapis_status, failing_path):
    error = TapisTransientError(503, "service unavailable")
    if failing_path == "get_job":
        tapis = FakeTapisClient(status=tapis_status, job_error=error)
    elif failing_path == "get_job_other_attempt":
        files = _files(_status_file(uuid=OTHER_UUID))
        tapis = FakeTapisClient(status=tapis_status, files=files, job_error=error)
    else:
        tapis = FakeTapisClient(status=tapis_status, files={failing_path: error})
    client = _client(tapis)

    with pytest.raises(PulsarClientTransportError):
        client.get_status()
    with pytest.raises(PulsarClientTransportError):
        client.full_status()


@pytest.mark.parametrize("tapis_status", ["FINISHED", "FAILED"])
@pytest.mark.parametrize(
    "body",
    [b"{not json", b"\xff\xfe\x00garbage", b"[1, 2, 3]", b'"complete"'],
    ids=["truncated", "not-utf8", "list", "string"],
)
def test_malformed_status_file_fails(tapis_status, body):
    tapis = FakeTapisClient(status=tapis_status, files=_files(body))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    _assert_synthesized(full_status, "unreadable status file")
    assert "not json" not in full_status["stderr"]


@pytest.mark.parametrize("stale_uuid", [OTHER_UUID, "unknown", None, ""])
def test_status_from_other_attempt_rejected(stale_uuid):
    # A complete status file left by an earlier attempt must never make this one "ok".
    tapis = FakeTapisClient(status="FINISHED", files=_files(_status_file(uuid=stale_uuid)))
    client = _client(tapis)

    assert client.get_status() == "failed"
    full_status = client.full_status()
    _assert_synthesized(full_status, "status file is from another attempt")
    assert full_status["returncode"] != 0


def test_client_uses_external_id_for_tapis_and_galaxy_id_for_paths():
    tapis = FakeTapisClient(status="FINISHED", files=_files(_status_file()))
    client = _client(tapis, external_id=TAPIS_UUID)

    assert client.get_status() == "complete"

    tapis_calls = [call for call in tapis.calls if call[0] in ("get_status", "get_job")]
    assert tapis_calls and all(call[1] == TAPIS_UUID for call in tapis_calls)
    downloads = [call[2] for call in tapis.calls if call[0] == "download"]
    assert downloads == [FULL_STATUS_PATH]
    assert tapis.tokens == {TOKEN}


def test_full_status_without_prior_get_status_reconciles():
    body = _status_file()
    tapis = FakeTapisClient(status="FINISHED", files=_files(body))

    # Galaxy builds a fresh client for finish_job, so full_status can't rely on an earlier poll.
    assert _client(tapis).full_status() == body
    assert tapis.calls[0] == ("get_status", TAPIS_UUID)


def test_full_status_does_not_cache_transport_errors():
    tapis = FakeTapisClient(status="FINISHED", files={FULL_STATUS_PATH: TapisTransientError(502, "bad gateway")})
    client = _client(tapis)

    with pytest.raises(PulsarClientTransportError):
        client.full_status()

    body = _status_file()
    tapis.files = _files(body)
    assert client.full_status() == body


def test_full_status_does_not_cache_non_terminal_reads():
    tapis = FakeTapisClient(status="RUNNING")
    client = _client(tapis)

    _assert_synthesized(client.full_status(), LAST_MESSAGE)

    body = _status_file()
    tapis.status = "FINISHED"
    tapis.files = _files(body)
    assert client.full_status() == body


def test_cancelled_full_status_uses_matching_status_file():
    body = _status_file(status="cancelled")
    tapis = FakeTapisClient(status="CANCELLED", files=_files(body))

    assert _client(tapis).full_status() == body


@pytest.mark.parametrize("method", ["get_status", "full_status"])
def test_missing_external_id_is_not_a_transport_error(method):
    tapis = FakeTapisClient()
    client = _client(tapis, external_id=None)

    with pytest.raises(ValueError, match="no Tapis job id"):
        getattr(client, method)()
    assert tapis.calls == []


def test_non_transient_status_file_error_propagates():
    error = TapisApiError(403, "permission denied")
    tapis = FakeTapisClient(status="FINISHED", files={FULL_STATUS_PATH: error})
    client = _client(tapis)

    with pytest.raises(TapisApiError) as excinfo:
        client.get_status()
    assert excinfo.value is error
    assert not isinstance(excinfo.value, PulsarClientTransportError)


def _call_get_status(client, tapis):
    tapis.status_error = TapisTransientError(429, "too many requests")
    client.get_status()


def _call_full_status(client, tapis):
    tapis.status_error = TapisTransientError(0, "transport error: ConnectionError")
    client.full_status()


def _call_status_file_read(client, tapis):
    tapis.files = {FULL_STATUS_PATH: TapisTransientError(504, "gateway timeout")}
    client.full_status()


def _fail_transiently(*args, **kwds):
    raise TapisTransientError(503, "unavailable")


def _call_put_file_mkdir(client, tapis):
    tapis.files_mkdir = _fail_transiently
    client.put_file("/galaxy/files/dataset_1.dat", "input", contents=b"ACGT")


def _call_put_file_contents(client, tapis):
    tapis.files_upload = _fail_transiently
    client.put_file("/galaxy/files/dataset_1.dat", "input", contents=b"ACGT")


def _call_put_file_from_path(client, tapis):
    tapis.files_upload_from = _fail_transiently
    client.put_file("/galaxy/files/dataset_1.dat", "input")


def _call_launch(client, tapis):
    tapis.submit_error = TapisTransientError(503, "unavailable")
    client.launch("true", job_config={"touch_outputs": []})


@pytest.mark.parametrize(
    "call",
    [
        _call_get_status,
        _call_full_status,
        _call_status_file_read,
        _call_put_file_mkdir,
        _call_put_file_contents,
        _call_put_file_from_path,
        _call_launch,
    ],
    ids=[
        "get_status",
        "full_status",
        "status_file_read",
        "put_file_mkdir",
        "put_file_contents",
        "put_file_from_path",
        "launch",
    ],
)
def test_transient_errors_keep_watching(call):
    tapis = FakeTapisClient(status="FINISHED", files=_files(_status_file()))
    client = _client(tapis)

    with pytest.raises(PulsarClientTransportError) as excinfo:
        call(client, tapis)

    assert isinstance(excinfo.value.__cause__, TapisTransientError)
    assert TOKEN not in str(excinfo.value)
