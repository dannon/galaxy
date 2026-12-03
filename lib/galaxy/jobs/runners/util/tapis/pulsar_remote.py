"""Far-side pieces of the Tapis/Pulsar transport: Pulsar app config and the LS6 job wrapper.

Everything here lives in ``<job_directory>/_tapis/`` on the execution system.
That name doesn't collide with Pulsar's own job directory layout, and its
contents are never collected back as job outputs.
"""

import shlex
from typing import Any

CONTROL_DIR = "_tapis"
LAUNCH_FILE = "pulsar_launch.json"
APP_CONFIG_FILE = "pulsar_app.yml"
WRAPPER_FILE = "pulsar_tapis_wrapper.sh"
STATUS_SCRIPT_FILE = "pulsar_full_status.py"
FULL_STATUS_FILE = "full_status.json"
WRAPPER_ERROR_FILE = "wrapper_error.txt"

_WRAPPER_TEMPLATE = """#!/bin/bash
set -u
umask 077
cd {control_dir} || exit 1
rm -f {full_status} {wrapper_error}

# Decides the exit code on every path, so an early exit still leaves a reason behind.
finish() {{
    rc=$?
    # System python3 on purpose: the check must not depend on the venv that may have just failed.
    if python3 -c 'import json, sys; sys.exit(0 if json.load(open(sys.argv[1]))["status"] == "complete" else 1)' {full_status} 2>/dev/null; then
        exit 0
    fi
    {{
        if [ ! -f submit.log ]; then
            echo "wrapper exited early (exit code $rc) before pulsar-submit ran"
        fi
        if [ -f submit.log ]; then
            echo "--- submit.log (last 50 lines) ---"
            tail -n 50 submit.log
        fi
        if [ -f status.log ]; then
            echo "--- status.log (last 20 lines) ---"
            tail -n 20 status.log
        fi
    }} > {wrapper_error} 2>&1
    exit 1
}}
trap finish EXIT

# TACC's apptainer module sources bash completion that reads unset variables.
set +u
module unload xalt 2>/dev/null || true
module load tacc-apptainer
set -u
export APPTAINER_TMPDIR=/tmp APPTAINER_CACHEDIR=$SCRATCH/apptainer-cache
{pythonpath_line}# pulsar-submit exits 0 even when it fails, so its exit code carries no information.
{venv}/bin/pulsar-submit --app_conf_path {app_config} --file {launch} --wait > submit.log 2>&1
{venv}/bin/python {status_script} {app_config} {job_id} "${{_tapisJobUUID:-unknown}}" {full_status} > status.log 2>&1
"""


def render_app_config(jobs_directory: str, job_directory: str) -> dict[str, Any]:
    """Pulsar app config for a single job, persisting its state inside that job's directory."""
    return {
        "staging_directory": jobs_directory,
        "persistence_directory": f"{job_directory}/{CONTROL_DIR}/persist",
        "managers": {"_default_": {"type": "queued_python", "monitor": "background"}},
        "tool_dependency_dir": "none",
    }


def render_wrapper(*, job_directory: str, pulsar_venv: str, job_id: str, pythonpath: str | None = None) -> str:
    """Bash wrapper the Tapis BATCH job runs on the compute node.

    ``pythonpath`` is only for the local test client; LS6's venv has its own ``galaxy-util``.
    """
    pythonpath_line = f"export PYTHONPATH={shlex.quote(pythonpath)}\n" if pythonpath else ""
    return _WRAPPER_TEMPLATE.format(
        control_dir=shlex.quote(f"{job_directory}/{CONTROL_DIR}"),
        venv=shlex.quote(pulsar_venv),
        job_id=shlex.quote(job_id),
        app_config=APP_CONFIG_FILE,
        launch=LAUNCH_FILE,
        status_script=STATUS_SCRIPT_FILE,
        full_status=FULL_STATUS_FILE,
        wrapper_error=WRAPPER_ERROR_FILE,
        pythonpath_line=pythonpath_line,
    )
