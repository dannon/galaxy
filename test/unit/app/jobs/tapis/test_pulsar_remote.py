"""Far-side Pulsar pieces: app config, LS6 wrapper and status writer."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from galaxy.jobs.runners.util.tapis import (
    pulsar_full_status,
    pulsar_remote,
)

GALAXY_LIB = str(Path(pulsar_remote.__file__).resolve().parents[5])
STATUS_SCRIPT = Path(pulsar_full_status.__file__).resolve()
WRITE_COMPLETE = 'echo \'{"status": "complete"}\' > full_status.json\n'


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _make_job(tmp_path: Path, *, submit_body: str, status_body: str):
    """Lay out a fake job dir + venv whose binaries are stubs."""
    venv = tmp_path / "venv"
    _write_exec(venv / "bin" / "pulsar-submit", "#!/bin/bash\n" + submit_body)
    _write_exec(venv / "bin" / "python", "#!/bin/bash\n" + status_body)
    job_dir = tmp_path / "job"
    control = job_dir / pulsar_remote.CONTROL_DIR
    control.mkdir(parents=True)
    wrapper = control / pulsar_remote.WRAPPER_FILE
    wrapper.write_text(pulsar_remote.render_wrapper(job_directory=str(job_dir), pulsar_venv=str(venv), job_id="42"))
    return control, wrapper


def _run_wrapper(wrapper: Path) -> subprocess.CompletedProcess:
    # `module` only exists on TACC; a no-op function lets the wrapper's lines run.
    env = dict(os.environ, SCRATCH=str(wrapper.parent))
    return subprocess.run(
        ["bash", "-c", f"module() {{ :; }}; export -f module; bash {wrapper}"],
        env=env,
        capture_output=True,
        text=True,
    )


def test_app_config_is_per_job():
    a = pulsar_remote.render_app_config("/scratch/jobs", "/scratch/jobs/1")
    b = pulsar_remote.render_app_config("/scratch/jobs", "/scratch/jobs/2")
    assert a["persistence_directory"] != b["persistence_directory"]
    assert a["persistence_directory"] == "/scratch/jobs/1/_tapis/persist"
    assert b["persistence_directory"].startswith("/scratch/jobs/2/")
    assert a["staging_directory"] == "/scratch/jobs"
    assert a["managers"] == {"_default_": {"type": "queued_python", "monitor": "background"}}
    assert a["tool_dependency_dir"] == "none"


def test_wrapper_loads_apptainer_without_pipe():
    text = pulsar_remote.render_wrapper(job_directory="/j", pulsar_venv="/v", job_id="1")
    lines = text.splitlines()
    assert lines[0] == "#!/bin/bash"
    assert "module load tacc-apptainer" in lines
    assert any(line.startswith("module unload xalt") for line in lines)
    assert "export APPTAINER_TMPDIR=/tmp APPTAINER_CACHEDIR=$SCRATCH/apptainer-cache" in lines
    assert not any("module load" in line and "|" in line for line in lines)
    assert "PYTHONPATH" not in text


def test_wrapper_sets_pythonpath_when_given():
    text = pulsar_remote.render_wrapper(job_directory="/j", pulsar_venv="/v", job_id="1", pythonpath="/x/lib")
    assert "export PYTHONPATH=/x/lib" in text.splitlines()


def test_wrapper_ignores_submit_exit_code(tmp_path):
    # The status file decides, whatever pulsar-submit exits with.
    _, wrapper = _make_job(
        tmp_path / "grumbled",
        submit_body="echo submit grumbled; exit 3\n",
        status_body='echo \'{"status": "complete"}\' > full_status.json\n',
    )
    assert _run_wrapper(wrapper).returncode == 0

    control, wrapper = _make_job(
        tmp_path,
        submit_body="echo submit failed badly; exit 0\n",
        status_body='echo \'{"status": "failed"}\' > full_status.json\n',
    )
    assert _run_wrapper(wrapper).returncode == 1
    assert "submit failed badly" in (control / pulsar_remote.WRAPPER_ERROR_FILE).read_text()


def test_wrapper_fails_when_status_missing(tmp_path):
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body="exit 0\n")
    assert _run_wrapper(wrapper).returncode == 1
    assert (control / pulsar_remote.WRAPPER_ERROR_FILE).exists()


def test_wrapper_fails_on_malformed_status(tmp_path):
    _, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body="echo '{not json' > full_status.json\n")
    assert _run_wrapper(wrapper).returncode == 1


def test_wrapper_removes_stale_status(tmp_path):
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body="exit 0\n")
    (control / pulsar_remote.FULL_STATUS_FILE).write_text('{"status": "complete"}')
    assert _run_wrapper(wrapper).returncode == 1


def test_wrapper_succeeds_on_complete(tmp_path):
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body=WRITE_COMPLETE)
    assert _run_wrapper(wrapper).returncode == 0
    assert not (control / pulsar_remote.WRAPPER_ERROR_FILE).exists()


def test_wrapper_passes_status_script_args(tmp_path):
    control, wrapper = _make_job(
        tmp_path,
        submit_body="exit 0\n",
        status_body='echo "$@" > args.txt\n' + WRITE_COMPLETE,
    )
    assert _run_wrapper(wrapper).returncode == 0
    expected = f"{pulsar_remote.STATUS_SCRIPT_FILE} {pulsar_remote.APP_CONFIG_FILE} 42 unknown {pulsar_remote.FULL_STATUS_FILE}"
    assert (control / "args.txt").read_text().strip() == expected


def test_status_writer_atomic_and_tagged(tmp_path):
    job_dir = tmp_path / "jobs" / "7"
    control = job_dir / pulsar_remote.CONTROL_DIR
    control.mkdir(parents=True)
    (control / pulsar_remote.APP_CONFIG_FILE).write_text(
        json.dumps(pulsar_remote.render_app_config(str(tmp_path / "jobs"), str(job_dir)))
    )
    launch: dict[str, Any] = {
        "job_id": "7",
        "command_line": "echo hi > ../outputs/out.txt",
        "setup_params": {"use_metadata": False},
        "remote_staging": {},
        "dependencies_description": None,
        "env": [],
        "requirements": [],
        "configs": [],
    }
    (control / pulsar_remote.LAUNCH_FILE).write_text(json.dumps(launch))
    env = dict(os.environ, PYTHONPATH=GALAXY_LIB)
    submit = subprocess.run(
        [
            str(Path(sys.executable).parent / "pulsar-submit"),
            "--app_conf_path",
            pulsar_remote.APP_CONFIG_FILE,
            "--file",
            pulsar_remote.LAUNCH_FILE,
            "--wait",
        ],
        cwd=control,
        env=env,
        capture_output=True,
        text=True,
    )
    out = control / pulsar_remote.FULL_STATUS_FILE
    writer = subprocess.run(
        [sys.executable, str(STATUS_SCRIPT), pulsar_remote.APP_CONFIG_FILE, "7", "uuid-123", out.name],
        cwd=control,
        env=env,
        capture_output=True,
        text=True,
    )
    assert writer.returncode == 0, writer.stderr + submit.stdout + submit.stderr
    status = json.loads(out.read_text())
    assert status["status"] == "complete", submit.stdout + submit.stderr
    assert status["returncode"] == 0
    assert status["tapis_job_uuid"] == "uuid-123"
    assert "out.txt" in status["outputs_directory_contents"]
    assert not list(control.glob("*.tmp"))


def test_wrapper_surfaces_status_writer_crash(tmp_path):
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body="echo 'BOOM traceback' >&2\n")
    assert _run_wrapper(wrapper).returncode == 1
    assert "BOOM traceback" in (control / pulsar_remote.WRAPPER_ERROR_FILE).read_text()


def test_wrapper_succeeds_on_complete_with_nonzero_returncode(tmp_path):
    _, wrapper = _make_job(
        tmp_path,
        submit_body="exit 0\n",
        status_body='echo \'{"status": "complete", "returncode": 1}\' > full_status.json\n',
    )
    assert _run_wrapper(wrapper).returncode == 0


def test_wrapper_fails_when_submit_missing(tmp_path):
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body="exit 0\n")
    (tmp_path / "venv" / "bin" / "pulsar-submit").unlink()
    assert _run_wrapper(wrapper).returncode == 1
    # The reason the user sees names what went missing.
    assert "pulsar-submit: No such file or directory" in (control / pulsar_remote.WRAPPER_ERROR_FILE).read_text()


def _run_wrapper_with_module(wrapper: Path, module_body: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, SCRATCH=str(wrapper.parent))
    return subprocess.run(
        ["bash", "-c", f"module() {{ {module_body}; }}; export -f module; bash {wrapper}"],
        env=env,
        capture_output=True,
        text=True,
    )


def test_wrapper_tolerates_module_reading_unset_variables(tmp_path):
    # TACC's apptainer module sources bash completion that reads unset variables.
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body=WRITE_COMPLETE)
    result = _run_wrapper_with_module(wrapper, ': "$SOME_UNSET_VAR_XYZ"')
    assert result.returncode == 0, result.stderr
    assert (control / "submit.log").exists()


def test_wrapper_early_exit_leaves_a_reason(tmp_path):
    control, wrapper = _make_job(tmp_path, submit_body="exit 0\n", status_body=WRITE_COMPLETE)
    result = _run_wrapper_with_module(wrapper, "exit 7")
    assert result.returncode != 0
    error = (control / pulsar_remote.WRAPPER_ERROR_FILE).read_text()
    assert "exited early" in error
    assert "7" in error
