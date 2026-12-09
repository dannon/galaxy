"""Pulsar-over-Tapis client: staging into the Pulsar job directory and launching the Tapis job."""

import json
import logging
from typing import (
    Any,
    cast,
)

import pytest
import yaml
from pulsar.client.action_mapper import FileActionMapper
from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.util import ExternalId

from galaxy.jobs.runners.util.tapis import pulsar_remote
from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.pulsar_client import (
    TapisIdentity,
    TapisPulsarClientManager,
)
from galaxy.jobs.runners.util.tapis.validate import validate_submit_request

JOBS_DIRECTORY = "/scratch/07/alice/galaxy/pulsar"
JOB_ID = "42"
JOB_DIR = f"{JOBS_DIRECTORY}/{JOB_ID}"
CONTROL_DIR = f"{JOB_DIR}/_tapis"
SYSTEM = "galaxy-ls6"
VENV = "/work/01234/alice/ls6/galaxy-pulsar/venv-0.16.2"
TAPIS_UUID = "0b1e5d6c-1111-2222-3333-444455556666-007"


class RecordingTapisClient:
    def __init__(self, submit_error=None, submit_response=None):
        self.submit_response = submit_response if submit_response is not None else {"uuid": TAPIS_UUID}
        self.calls = []
        self.uploads = {}
        self.submits = []
        self.tokens = set()
        self.submit_error = submit_error

    def files_mkdir(self, system_id, path, *, token):
        self.tokens.add(token)
        self.calls.append(("mkdir", system_id, path))

    def files_upload(self, system_id, path, content, *, token):
        assert isinstance(content, bytes)
        self.tokens.add(token)
        self.calls.append(("upload", system_id, path))
        self.uploads[path] = content

    def files_upload_from(self, system_id, path, local_path, *, token):
        self.tokens.add(token)
        self.calls.append(("upload", system_id, path))
        with open(local_path, "rb") as fh:
            self.uploads[path] = fh.read()

    def files_delete(self, system_id, path, *, token):
        self.tokens.add(token)
        self.calls.append(("delete", system_id, path))

    def submit_job(self, request, *, token):
        self.tokens.add(token)
        self.calls.append(("submit",))
        self.submits.append(request)
        if self.submit_error:
            raise self.submit_error
        return self.submit_response


def _params(**extra):
    params = {
        "exec_system_id": SYSTEM,
        "app_id": "galaxy-pulsar-runner",
        "app_version": "0.1",
        "pulsar_venv": VENV,
        "default_file_action": "transfer",
        "tapis_job_params": {
            "execSystemLogicalQueue": "development",
            "schedulerOptions": ["-A ABC12345"],
            "maxMinutes": "30",
            "nodeCount": 1,
            "coresPerNode": 4,
        },
    }
    params.update(extra)
    return params


def _identity(token="user-token"):
    return TapisIdentity(username="alice", token=token, jobs_directory=JOBS_DIRECTORY)


def _client(tapis=None, params=None, identity=None, **kwds):
    tapis = tapis or RecordingTapisClient()
    manager = TapisPulsarClientManager(tapis)
    client = manager.get_client(params or _params(), JOB_ID, identity=identity or _identity(), **kwds)
    return tapis, client


def _launch(client, **kwds):
    kwds.setdefault("job_config", {"touch_outputs": ["dataset_7.dat"]})
    return client.launch("cat inputs/dataset_1.dat > outputs/dataset_7.dat", **kwds)


def test_put_file_uploads_into_pulsar_job_dir(tmp_path):
    local = tmp_path / "dataset_1.dat"
    local.write_bytes(b"ACGT\n")
    tapis, client = _client()

    response = client.put_file(str(local), "input")

    remote = f"{JOB_DIR}/inputs/dataset_1.dat"
    assert response == {"path": remote}
    assert tapis.calls[:3] == [
        ("delete", SYSTEM, JOB_DIR),
        ("mkdir", SYSTEM, JOB_DIR),
        ("mkdir", SYSTEM, f"{JOB_DIR}/inputs"),
    ]
    assert tapis.uploads[remote] == b"ACGT\n"
    assert tapis.tokens == {"user-token"}


def test_put_file_contents_and_mkdir_once_per_directory(tmp_path):
    tapis, client = _client()

    client.put_file(str(tmp_path / "galaxy.json"), "config", contents="rewritten")
    client.put_file(str(tmp_path / "other.json"), "config", contents="more")
    client.put_file(str(tmp_path / "tool.xml"), "tool", name="sub/tool.xml", contents=b"<tool/>")

    assert tapis.uploads[f"{JOB_DIR}/configs/galaxy.json"] == b"rewritten"
    assert tapis.uploads[f"{JOB_DIR}/configs/other.json"] == b"more"
    assert tapis.uploads[f"{JOB_DIR}/tool_files/sub/tool.xml"] == b"<tool/>"
    assert [c[2] for c in tapis.calls if c[0] == "mkdir"] == [
        JOB_DIR,
        f"{JOB_DIR}/configs",
        f"{JOB_DIR}/tool_files/sub",
    ]


def test_put_file_takes_pulsar_executable_flag(tmp_path):
    # Pulsar 0.16.4's stager passes executable= on every put_file call.
    script = tmp_path / "wrapper.sh"
    script.write_bytes(b"#!/bin/sh\n")
    tapis, client = _client()

    client.put_file(str(script), "tool", action_type="transfer", executable=True)
    client.put_file(str(tmp_path / "tool.xml"), "tool", contents=b"<tool/>", executable=False)

    assert tapis.uploads[f"{JOB_DIR}/tool_files/wrapper.sh"] == b"#!/bin/sh\n"
    assert tapis.uploads[f"{JOB_DIR}/tool_files/tool.xml"] == b"<tool/>"


def test_launch_message_includes_touch_outputs():
    tapis, client = _client()

    _launch(client, job_config={"touch_outputs": ["dataset_7.dat", "dataset_8.dat"]})

    message = json.loads(tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.LAUNCH_FILE}"])
    assert message["touch_outputs"] == ["dataset_7.dat", "dataset_8.dat"]
    assert message["job_id"] == JOB_ID
    assert message["command_line"].startswith("cat ")


def test_launch_drops_resubmission_count():
    tapis, client = _client(params=_params(resubmission_count=1))

    _launch(client)

    message = json.loads(tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.LAUNCH_FILE}"])
    assert "resubmission_count" not in message
    # It is still how a later search tells this attempt's job from the one before.
    assert tapis.submits[0]["tags"] == [f"galaxy-job:{JOB_ID}", "galaxy-attempt:1"]


def test_launch_passes_cvmfsexec_through():
    cvmfsexec = {"path": "/work/x/cvmfsexec", "repositories": ["singularity.galaxyproject.org"], "mode": "mountrepo"}
    tapis, client = _client(params=_params(cvmfsexec=cvmfsexec))

    _launch(client)

    message = json.loads(tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.LAUNCH_FILE}"])
    assert message["cvmfsexec"] == cvmfsexec


def test_no_secrets_reach_ls6(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    galaxy = "https://galaxy.example.org/api/jobs/f2db41e1fa331b3e"
    identity = _identity(token="SENTINEL_TOKEN")
    tapis, client = _client(
        identity=identity,
        files_endpoint=f"{galaxy}/files?job_key=SENTINEL_KEY",
        token_endpoint=f"{galaxy}/oidc-tokens?job_key=SENTINEL_KEY",
    )
    local = tmp_path / "dataset_1.dat"
    local.write_bytes(b"ACGT\n")
    client.put_file(str(local), "input")
    client.put_file(str(tmp_path / "cfg"), "config", contents="x")

    # Galaxy builds remote_staging from the client, so this is the path the job key would take.
    remote_staging = {"action_mapper": FileActionMapper(client).to_dict(), "client_outputs": {}}
    _launch(client, remote_staging=remote_staging, token_endpoint=f"{galaxy}/oidc-tokens?job_key=SENTINEL_KEY")

    assert tapis.submits
    assert tapis.tokens == {"SENTINEL_TOKEN"}
    for sentinel in ("SENTINEL_TOKEN", "SENTINEL_KEY"):
        for path, content in tapis.uploads.items():
            assert sentinel.encode() not in content, path
        assert sentinel not in json.dumps(tapis.submits)
        assert sentinel not in json.dumps(client.destination_params, default=str)
        assert sentinel not in caplog.text
    assert "SENTINEL_TOKEN" not in repr(identity)


def test_launch_request_shape():
    tapis, client = _client()

    external_id = _launch(client)

    assert isinstance(external_id, ExternalId)
    assert external_id.external_id == TAPIS_UUID
    request = tapis.submits[0]
    assert validate_submit_request(request) == []
    wrapper = f"{CONTROL_DIR}/{pulsar_remote.WRAPPER_FILE}"
    assert request["appId"] == "galaxy-pulsar-runner"
    assert request["appVersion"] == "0.1"
    # The generic app defaults to FORK, which would run the job on the login node.
    assert request["jobType"] == "BATCH"
    assert request["execSystemId"] == SYSTEM
    assert request["execSystemExecDir"] == CONTROL_DIR
    assert request["execSystemInputDir"] == CONTROL_DIR
    assert request["execSystemOutputDir"] == CONTROL_DIR
    # Archiving onto the output dir itself: Tapis does no archive transfer.
    assert request["archiveSystemId"] == SYSTEM
    assert request["archiveSystemDir"] == CONTROL_DIR
    assert request["archiveOnAppError"] is True
    assert "archiveFilter" not in request["parameterSet"]
    assert request["parameterSet"]["appArgs"] == [{"name": "wrapperPath", "arg": wrapper}]
    assert request["parameterSet"]["schedulerOptions"] == [{"name": "opt0", "arg": "-A ABC12345"}]
    assert request["execSystemLogicalQueue"] == "development"
    assert request["maxMinutes"] == 30
    assert request["nodeCount"] == 1
    assert request["coresPerNode"] == 4
    assert request["tags"] == [f"galaxy-job:{JOB_ID}", "galaxy-attempt:0"]

    control_files = {
        pulsar_remote.LAUNCH_FILE,
        pulsar_remote.APP_CONFIG_FILE,
        pulsar_remote.WRAPPER_FILE,
        pulsar_remote.STATUS_SCRIPT_FILE,
    }
    submit_index = tapis.calls.index(("submit",))
    uploaded_before = {c[2] for c in tapis.calls[:submit_index] if c[0] == "upload"}
    assert {f"{CONTROL_DIR}/{name}" for name in control_files} <= uploaded_before
    assert ("mkdir", SYSTEM, CONTROL_DIR) in tapis.calls[:submit_index]


def test_launch_uploads_wrapper_and_status_script():
    tapis, client = _client()

    _launch(client)

    wrapper = tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.WRAPPER_FILE}"].decode()
    assert wrapper == pulsar_remote.render_wrapper(job_directory=JOB_DIR, pulsar_venv=VENV, job_id=JOB_ID)
    status_script = tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.STATUS_SCRIPT_FILE}"].decode()
    assert "def write_full_status" in status_script
    assert "PYTHONPATH" not in wrapper


def test_launch_wrapper_carries_the_managers_pythonpath():
    tapis = RecordingTapisClient()
    manager = TapisPulsarClientManager(cast(Any, tapis), wrapper_pythonpath="/opt/galaxy/lib")
    client = manager.get_client(_params(), JOB_ID, identity=_identity())

    _launch(client)

    wrapper = tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.WRAPPER_FILE}"].decode()
    assert wrapper == pulsar_remote.render_wrapper(
        job_directory=JOB_DIR, pulsar_venv=VENV, job_id=JOB_ID, pythonpath="/opt/galaxy/lib"
    )


def test_launch_queue_shorthand():
    params = _params(tapis_job_params={"queue": "normal"})
    tapis, client = _client(params=params)

    _launch(client)

    request = tapis.submits[0]
    assert request["execSystemLogicalQueue"] == "normal"
    assert "maxMinutes" not in request
    assert "schedulerOptions" not in request["parameterSet"]


def test_launch_job_type_fork_override():
    tapis, client = _client(params=_params(tapis_job_params={"jobType": "FORK"}))

    _launch(client)

    request = tapis.submits[0]
    assert request["jobType"] == "FORK"
    assert validate_submit_request(request) == []


def test_launch_passes_memory_through():
    tapis, client = _client(params=_params(tapis_job_params={"memoryMB": "4096"}))

    _launch(client)

    request = tapis.submits[0]
    assert request["memoryMB"] == 4096
    assert validate_submit_request(request) == []


def test_launch_batch_without_queue_sends_none():
    tapis, client = _client(params=_params(tapis_job_params={}))

    _launch(client)

    request = tapis.submits[0]
    assert request["jobType"] == "BATCH"
    assert "execSystemLogicalQueue" not in request


@pytest.mark.parametrize("job_type", ["batch", "fork", "SLURM", "", 1])
def test_invalid_job_type_rejected_at_construction(job_type):
    with pytest.raises(ValueError, match="jobType"):
        _client(params=_params(tapis_job_params={"jobType": job_type}))


def test_launch_rejects_container_info():
    tapis, client = _client()

    with pytest.raises(ValueError, match="container"):
        _launch(client, container_info={"container_id": "busybox", "guest_ports": None})

    assert not tapis.submits


def test_launch_merges_pulsar_app_config():
    tapis, client = _client()

    _launch(
        client,
        pulsar_app_config={
            "staging_directory": "/somewhere/else",
            "persistence_directory": "/shared/persist",
            "tool_dependency_dir": "/deps",
            "dependency_resolution": {"resolvers": [{"type": "conda"}]},
            "manager": {"type": "queued_drmaa", "staging_directory": "/m/stage", "min_polling_interval": 5},
            "managers": {
                "_default_": {"persistence_directory": "/m/persist", "num_concurrent_jobs": 2},
                "other": {"type": "queued_slurm"},
            },
        },
    )

    app_config = yaml.safe_load(tapis.uploads[f"{CONTROL_DIR}/{pulsar_remote.APP_CONFIG_FILE}"])
    assert app_config["staging_directory"] == JOBS_DIRECTORY
    assert app_config["persistence_directory"] == f"{CONTROL_DIR}/persist"
    assert app_config["tool_dependency_dir"] == "/deps"
    assert app_config["dependency_resolution"] == {"resolvers": [{"type": "conda"}]}
    assert "manager" not in app_config
    assert app_config["managers"] == {
        "_default_": {
            "type": "queued_python",
            "monitor": "background",
            "min_polling_interval": 5,
            "num_concurrent_jobs": 2,
        }
    }


def test_launch_transient_submit_error_is_transport_error():
    error = TapisTransientError(503, "service unavailable")
    tapis, client = _client(tapis=RecordingTapisClient(submit_error=error))

    with pytest.raises(PulsarClientTransportError) as excinfo:
        _launch(client)

    assert excinfo.value.__cause__ is error


@pytest.mark.parametrize("response", [{"status": "PENDING"}, {"uuid": ""}, "not-a-record"])
def test_launch_submit_without_uuid_is_api_error(response):
    tapis, client = _client(tapis=RecordingTapisClient(submit_response=response), identity=_identity("SENTINEL_TOKEN"))

    with pytest.raises(TapisApiError, match="no job uuid") as excinfo:
        _launch(client)

    assert "SENTINEL_TOKEN" not in str(excinfo.value)


class LostResponseTapisClient(RecordingTapisClient):
    """Tapis accepts the job, then the response never arrives."""

    def __init__(self, accepted=True, search_error=None, **kwds):
        super().__init__(submit_error=TapisTransientError(0, "transport error: ReadTimeout"), **kwds)
        self.accepted = accepted
        self.search_error = search_error
        self.jobs: dict[str, dict[str, Any]] = {}

    def submit_job(self, request, *, token):
        if self.accepted:
            self.jobs[TAPIS_UUID] = {
                "uuid": TAPIS_UUID,
                "status": "PENDING",
                "tags": request["tags"],
                "execSystemExecDir": request["execSystemExecDir"],
            }
        return super().submit_job(request, token=token)

    def search_jobs_by_tag(self, tag, *, token):
        self.calls.append(("search", tag))
        if self.search_error:
            raise self.search_error
        return [{"uuid": uuid} for uuid, job in self.jobs.items() if tag in job["tags"]]

    def get_job(self, uuid, *, token):
        self.calls.append(("get_job", uuid))
        return self.jobs[uuid]


def test_launch_whose_response_was_lost_watches_the_job_tapis_accepted():
    tapis, client = _client(tapis=LostResponseTapisClient())

    assert _launch(client).external_id == TAPIS_UUID
    assert [call for call in tapis.calls if call[0] == "submit"] == [("submit",)]


@pytest.mark.parametrize(
    "tapis",
    [
        LostResponseTapisClient(accepted=False),
        LostResponseTapisClient(search_error=TapisTransientError(503, "service unavailable")),
    ],
    ids=["not-accepted", "search-fails"],
)
def test_launch_whose_response_was_lost_without_a_job_is_a_transport_error(tapis):
    tapis, client = _client(tapis=tapis)

    with pytest.raises(PulsarClientTransportError) as excinfo:
        _launch(client)

    assert "ReadTimeout" in str(excinfo.value)
    assert [call for call in tapis.calls if call[0] == "submit"] == [("submit",)]
