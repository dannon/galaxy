"""The local Tapis client: the same calls and errors as TapisClient, on this machine."""

import os
import subprocess
import time

import psutil
import pytest

from galaxy.jobs.runners.util.tapis.client import TapisApiError
from galaxy.jobs.runners.util.tapis.local_client import LocalTapisClient
from galaxy.jobs.runners.util.tapis.systems import (
    PerUserSystemError,
    require_per_user_system,
)
from galaxy.jobs.runners.util.tapis.testing import FAKE_ACCESS_TOKEN

TOKEN = FAKE_ACCESS_TOKEN
SYSTEM = "local"


def _client():
    return LocalTapisClient(python_path="/unused")


def _submit(client, tmp_path, script, tags=None):
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text(f"#!/bin/bash\nset -u\n{script}\n")
    request = {
        "execSystemExecDir": str(tmp_path),
        "parameterSet": {"appArgs": [{"name": "wrapperPath", "arg": str(wrapper)}]},
        "tags": tags or [],
    }
    return client.submit_job(request, token=TOKEN)["uuid"]


def _wait_for(client, uuid, statuses, timeout=20):
    deadline = time.time() + timeout
    while (status := client.get_status(uuid, token=TOKEN)["status"]) not in statuses:
        assert time.time() < deadline, f"stuck in {status}"
        time.sleep(0.05)
    return status


def test_files_round_trip(tmp_path):
    client = _client()
    job_dir = str(tmp_path / "job" / "inputs")
    client.files_mkdir(SYSTEM, job_dir, token=TOKEN)
    client.files_upload(SYSTEM, f"{job_dir}/a.txt", b"ACGT\n", token=TOKEN)
    assert client.files_download(SYSTEM, f"{job_dir}/a.txt", token=TOKEN) == b"ACGT\n"
    local = tmp_path / "local.txt"
    local.write_bytes(b"from disk\n")
    client.files_upload_from(SYSTEM, f"{job_dir}/b.txt", str(local), token=TOKEN)
    copy = tmp_path / "copy.txt"
    client.files_download_to(SYSTEM, f"{job_dir}/b.txt", str(copy), token=TOKEN)
    assert copy.read_bytes() == b"from disk\n"
    assert not os.path.exists(f"{copy}.part")
    client.files_delete(SYSTEM, str(tmp_path / "job"), token=TOKEN)
    assert not os.path.exists(tmp_path / "job")
    # Already gone counts as deleted, as it does for Tapis.
    client.files_delete(SYSTEM, str(tmp_path / "job"), token=TOKEN)


def test_missing_files_are_404(tmp_path):
    client = _client()
    for call in (
        lambda: client.files_download(SYSTEM, str(tmp_path / "missing"), token=TOKEN),
        lambda: client.files_download_to(SYSTEM, str(tmp_path / "missing"), str(tmp_path / "x"), token=TOKEN),
        # No implicit parent directories: the Pulsar client must make them.
        lambda: client.files_upload(SYSTEM, str(tmp_path / "no-dir" / "f"), b"", token=TOKEN),
    ):
        with pytest.raises(TapisApiError) as exc_info:
            call()
        assert exc_info.value.status == 404


def test_other_tokens_and_relative_paths_rejected(tmp_path):
    client = _client()
    with pytest.raises(TapisApiError) as exc_info:
        client.files_mkdir(SYSTEM, str(tmp_path / "d"), token="someone-else")
    assert exc_info.value.status == 403
    with pytest.raises(TapisApiError) as exc_info:
        client.files_mkdir(SYSTEM, "relative/d", token=TOKEN)
    assert exc_info.value.status == 400


def test_unknown_job_is_404():
    with pytest.raises(TapisApiError) as exc_info:
        _client().get_status("no-such-job", token=TOKEN)
    assert exc_info.value.status == 404


def test_wrapper_runs_with_tapis_environment(tmp_path):
    client = _client()
    uuid = _submit(client, tmp_path, 'module load tacc-apptainer\necho "$_tapisJobUUID $SCRATCH" > env.txt')
    assert _wait_for(client, uuid, {"FINISHED", "FAILED"}) == "FINISHED"
    job_uuid, scratch = (tmp_path / "env.txt").read_text().split()
    assert job_uuid == uuid
    assert os.path.isdir(scratch)


def test_wrapper_exit_code_decides_failure(tmp_path):
    client = _client()
    uuid = _submit(client, tmp_path, "exit 3")
    assert _wait_for(client, uuid, {"FINISHED", "FAILED"}) == "FAILED"
    assert client.get_job(uuid, token=TOKEN)["lastMessage"] == "wrapper exited with code 3"


def test_cancel_kills_the_whole_tree(tmp_path):
    client = _client()
    # Like Pulsar's tool launch: a child in its own process group.
    script = "python3 -c 'import os, time; os.setpgrp(); time.sleep(60)' &\necho $! > child.pid\nwait"
    uuid = _submit(client, tmp_path, script)
    _wait_for(client, uuid, {"RUNNING"})
    pid_file = tmp_path / "child.pid"
    deadline = time.time() + 10
    while not pid_file.exists() or not pid_file.read_text().strip():
        assert time.time() < deadline
        time.sleep(0.05)
    child = int(pid_file.read_text())

    client.cancel_job(uuid, token=TOKEN)

    assert client.get_status(uuid, token=TOKEN)["status"] == "CANCELLED"
    assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE
    # The killed wrapper's exit doesn't overwrite the cancellation.
    time.sleep(0.5)
    assert client.get_status(uuid, token=TOKEN)["status"] == "CANCELLED"
    with pytest.raises(TapisApiError) as exc_info:
        client.cancel_job(uuid, token=TOKEN)
    assert exc_info.value.status == 400


def test_job_that_cannot_start_fails_instead_of_staying_queued(tmp_path, monkeypatch):
    client = _client()

    def refuse(*args, **kwds):
        raise OSError("fork failed")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    uuid = _submit(client, tmp_path, "true")

    assert _wait_for(client, uuid, {"FINISHED", "FAILED"}) == "FAILED"
    assert "fork failed" in client.get_job(uuid, token=TOKEN)["lastMessage"]


@pytest.mark.parametrize("job_type", ["BATCH", "FORK"])
def test_job_type_is_accepted_and_ignored(tmp_path, job_type):
    client = _client()
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text("#!/bin/bash\nexit 0\n")
    request = {
        "jobType": job_type,
        "execSystemExecDir": str(tmp_path),
        "parameterSet": {"appArgs": [{"name": "wrapperPath", "arg": str(wrapper)}]},
    }
    uuid = client.submit_job(request, token=TOKEN)["uuid"]
    _wait_for(client, uuid, {"FINISHED"})


def test_missing_exec_dir_is_created(tmp_path):
    client = _client()
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text("#!/bin/bash\ntrue\n")
    exec_dir = tmp_path / "not-yet"
    request = {
        "execSystemExecDir": str(exec_dir),
        "parameterSet": {"appArgs": [{"name": "wrapperPath", "arg": str(wrapper)}]},
    }
    uuid = client.submit_job(request, token=TOKEN)["uuid"]
    assert _wait_for(client, uuid, {"FINISHED", "FAILED"}) == "FINISHED"
    assert exec_dir.is_dir()


def test_cancel_leaves_nothing_to_run_after_it(tmp_path):
    # The wrapper's next step after its (killed) child would be the status writer; it must never run.
    client = _client()
    script = "sleep 60\ntouch after-cancel.txt"
    uuid = _submit(client, tmp_path, script)
    _wait_for(client, uuid, {"RUNNING"})
    time.sleep(0.2)

    client.cancel_job(uuid, token=TOKEN)

    time.sleep(1)
    assert not (tmp_path / "after-cancel.txt").exists()


def test_jobs_outlive_the_client(tmp_path):
    uuid = _submit(_client(), tmp_path, "true")
    assert _wait_for(_client(), uuid, {"FINISHED", "FAILED"}) == "FINISHED"


def test_systems_pass_the_per_user_check():
    require_per_user_system(_client(), SYSTEM, TOKEN)
    with pytest.raises(PerUserSystemError):
        require_per_user_system(_client(), SYSTEM, "a real user's token")


def test_jobs_are_found_by_tag(tmp_path):
    client = _client()
    tag = f"galaxy-job:{tmp_path.name}"
    tagged = _submit(client, tmp_path, "exit 0", tags=[tag, "galaxy-attempt:0"])
    _submit(client, tmp_path, "exit 0", tags=[f"{tag}0"])

    found = client.search_jobs_by_tag(tag, token=TOKEN)

    assert [record["uuid"] for record in found] == [tagged]
    job = client.get_job(tagged, token=TOKEN)
    assert job["tags"] == [tag, "galaxy-attempt:0"]
    assert job["execSystemExecDir"] == str(tmp_path)
    with pytest.raises(TapisApiError):
        client.search_jobs_by_tag(tag, token="a real user's token")
