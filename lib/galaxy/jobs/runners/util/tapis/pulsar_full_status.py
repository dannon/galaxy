"""Publish a Pulsar job's final status as JSON for Galaxy to read back.

Runs on the compute node after ``pulsar-submit --wait``, using the same Pulsar
venv, so it must stay standalone: only ``pulsar`` and the standard library.

Usage: pulsar_full_status.py <app_config_path> <job_id> <tapis_job_uuid> <out_path>
"""

import json
import os
import sys

from pulsar.main import PulsarManagerConfigBuilder
from pulsar.manager_endpoint_util import status_dict
from pulsar.scripts.submit_util import manager_from_args


def write_full_status(app_config_path: str, job_id: str, tapis_job_uuid: str, out_path: str) -> None:
    config_builder = PulsarManagerConfigBuilder(app_conf_path=app_config_path)
    manager, app = manager_from_args(config_builder)
    try:
        status = status_dict(manager, job_id)
    finally:
        app.shutdown()
    status["tapis_job_uuid"] = tapis_job_uuid
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w") as fh:
        json.dump(status, fh)
    # Galaxy polls this file; replace keeps it from ever being read half-written.
    os.replace(tmp_path, out_path)


if __name__ == "__main__":
    write_full_status(*sys.argv[1:5])
