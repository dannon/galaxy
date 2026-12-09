"""Galaxy's real queue, poll and finish path through the Pulsar-over-Tapis runner, with no network.

The runner talks to ``LocalTapisClient``, which maps Tapis paths straight onto the
local filesystem and runs the far-side wrapper with bash, so everything the wrapper,
``pulsar-submit`` and the status writer do happens for real.
"""

import json
import os
import shutil
import string
import sys
import tempfile
import time

from sqlalchemy import (
    create_engine,
    select,
    update,
)

from galaxy import model
from galaxy.jobs.runners.pulsar_tapis import PulsarTapisJobRunner
from galaxy.jobs.runners.util.tapis.local_client import LocalTapisClient
from galaxy.jobs.runners.util.tapis.testing import FAKE_ACCESS_TOKEN
from galaxy_test.base.populators import DatasetPopulator
from galaxy_test.driver import integration_util

SCRIPT_DIRECTORY = os.path.abspath(os.path.dirname(__file__))
JOB_CONFIG_TEMPLATE = os.path.join(SCRIPT_DIRECTORY, "pulsar_tapis_local_job_conf.yml")
JOB_CONFIG_SUFFIX = "_pulsar_tapis_local_job_conf.yml"
BAD_VENV = "/nonexistent/galaxy-pulsar-venv"
RUNNER_ID = "pulsar_tapis"


def _render_job_config(jobs_directory: str) -> str:
    with open(JOB_CONFIG_TEMPLATE) as template_file:
        template = string.Template(template_file.read())
    rendered = template.substitute(jobs_directory=jobs_directory, pulsar_venv=sys.prefix, bad_venv=BAD_VENV)
    with tempfile.NamedTemporaryFile(suffix=JOB_CONFIG_SUFFIX, mode="w", delete=False) as job_conf:
        job_conf.write(rendered)
    return job_conf.name


class PulsarTapisLocalTestCase(integration_util.IntegrationTestCase):
    framework_tool_and_types = True
    dataset_populator: DatasetPopulator
    jobs_directory: str
    job_config_path: str

    def setUp(self) -> None:
        super().setUp()
        self.dataset_populator = DatasetPopulator(self.galaxy_interactor)

    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        # Job ids restart with every fresh database, so each Galaxy gets its own jobs directory;
        # a restart passes the saved config back in, and a recovered job must find the one it ran in.
        if not str(config.get("job_config_file", "")).endswith(JOB_CONFIG_SUFFIX):
            cls.jobs_directory = os.path.realpath(tempfile.mkdtemp(prefix="pulsar_tapis_local_"))
            cls.job_config_path = _render_job_config(cls.jobs_directory)
            config["job_config_file"] = cls.job_config_path
        # Celery tasks stay enabled: user-defined and YAML tool tests are submitted to POST /api/jobs,
        # which requires them.
        config["metadata_strategy"] = "directory"
        config["retry_metadata_internally"] = False
        config["cleanup_job"] = "never"

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            shutil.rmtree(cls.jobs_directory, ignore_errors=True)
            if os.path.exists(cls.job_config_path):
                os.unlink(cls.job_config_path)

    def _runner(self) -> PulsarTapisJobRunner:
        dispatcher = self._app.job_manager.job_handler.dispatcher
        assert dispatcher is not None
        runner = dispatcher.job_runners[RUNNER_ID]
        assert isinstance(runner, PulsarTapisJobRunner)
        return runner

    def _tapis(self) -> LocalTapisClient:
        tapis = self._runner().client_manager.tapis_client
        assert isinstance(tapis, LocalTapisClient)
        return tapis

    def _job(self, job_id: str) -> dict:
        response = self.dataset_populator._get(f"jobs/{job_id}", {"full": True}, admin=True)
        response.raise_for_status()
        return response.json()

    def _tapis_status(self, uuid: str) -> str:
        return self._tapis().get_status(uuid, token=FAKE_ACCESS_TOKEN)["status"]

    def _wait_for_tapis_status(self, uuid: str, status: str, timeout: float = 60) -> None:
        deadline = time.time() + timeout
        while self._tapis_status(uuid) != status:
            assert time.time() < deadline, f"Tapis job {uuid} never reached {status}"
            time.sleep(0.5)

    def _start_sleeping_job(self, history_id: str, sleep_time: int = 60) -> tuple[str, str, dict]:
        """A running job, as Galaxy and Tapis both see it: (Galaxy job id, Tapis uuid, run response)."""
        dataset = self.dataset_populator.new_dataset(history_id, content="sleepy\n", wait=True)
        return self._start_running_job(
            history_id, "cat_data_and_sleep", {"input1": {"src": "hda", "id": dataset["id"]}, "sleep_time": sleep_time}
        )

    def _start_running_job(self, history_id: str, tool_id: str, inputs: dict) -> tuple[str, str, dict]:
        response = self.dataset_populator.run_tool(tool_id, inputs, history_id)
        job_id = response["jobs"][0]["id"]
        state = self.dataset_populator.wait_for_job(job_id, ok_states=["running"])
        assert state == "running", self._job(job_id)
        uuid = self._job(job_id)["external_id"]
        assert uuid
        self._wait_for_tapis_status(uuid, "RUNNING")
        return job_id, uuid, response

    def _assert_runner_still_works(self, history_id: str) -> None:
        # The history already holds the earlier job's failed output, so wait on jobs, not the history.
        dataset = self.dataset_populator.new_dataset(history_id, content="still alive\n")
        response = self.dataset_populator.run_tool("cat1", {"input1": {"src": "hda", "id": dataset["id"]}}, history_id)
        self.dataset_populator.wait_for_job(response["jobs"][0]["id"], assert_ok=True)
        content = self.dataset_populator.get_history_dataset_content(
            history_id, dataset=response["outputs"][0], wait=False
        )
        assert content == "still alive\n"


class TestPulsarTapisLocalIntegration(PulsarTapisLocalTestCase):
    def test_empty_output(self):
        with self.dataset_populator.test_history() as history_id:
            response = self.dataset_populator.run_tool("empty_output", {}, history_id)
            self.dataset_populator.wait_for_job(response["jobs"][0]["id"], assert_ok=True)
            content = self.dataset_populator.get_history_dataset_content(history_id, dataset=response["outputs"][0])
            assert content == ""

    def test_never_written_output(self):
        # The tool only echoes; Pulsar's touch_outputs leaves an empty file for its declared output.
        with self.dataset_populator.test_history() as history_id:
            response = self.dataset_populator.run_tool("conditional_name_digit_suffix", {}, history_id)
            job_id = response["jobs"][0]["id"]
            # As with any runner: a tool that exits 0 without writing an output gets an empty ok dataset.
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            output = self.dataset_populator.get_history_dataset_details(history_id, dataset=response["outputs"][0])
            assert output["file_size"] == 0
            remote_output = os.path.join(
                self.jobs_directory,
                str(self._app.security.decode_id(job_id)),
                "outputs",
                f"dataset_{output['uuid']}.dat",
            )
            # The far side made it, so the collection fetched a file instead of skipping a missing one.
            assert os.path.isfile(remote_output)
            assert os.path.getsize(remote_output) == 0

    def test_exit_code_from_file(self):
        with self.dataset_populator.test_history() as history_id:
            # Not a number: sh complains on stderr and exits non-zero.
            dataset = self.dataset_populator.new_dataset(history_id, content="not_a_number", wait=True)
            response = self.dataset_populator.run_tool(
                "exit_code_from_file", {"input": {"src": "hda", "id": dataset["id"]}}, history_id
            )
            job_id = response["jobs"][0]["id"]
            assert self.dataset_populator.wait_for_job(job_id) == "error"
            job = self._job(job_id)
            assert job["exit_code"] not in (None, 0)
            assert "not_a_number" in job["tool_stderr"]

    def test_missing_pulsar_venv_fails_the_job(self):
        # The "cat" tool is mapped to a destination whose Pulsar venv doesn't exist.
        with self.dataset_populator.test_history() as history_id:
            dataset = self.dataset_populator.new_dataset(history_id, content="abc\n", wait=True)
            response = self.dataset_populator.run_tool(
                "cat", {"input1": {"src": "hda", "id": dataset["id"]}}, history_id
            )
            job_id = response["jobs"][0]["id"]
            assert self.dataset_populator.wait_for_job(job_id) == "error"
            job = self._job(job_id)
            assert self._tapis_status(job["external_id"]) == "FAILED"
            output = self.dataset_populator.get_history_dataset_details(
                history_id, dataset=response["outputs"][0], assert_ok=False
            )
            assert output["state"] == "error"
            assert "Tapis job FAILED without a Pulsar status file" in output["misc_info"]
            # The wrapper's own output, naming the missing venv, reaches the user.
            assert f"{BAD_VENV}/bin/pulsar-submit" in job["stderr"]

    def test_concurrent_jobs(self):
        with self.dataset_populator.test_history() as history_id:
            first = self.dataset_populator.new_dataset(history_id, content="first\n", wait=True)
            second = self.dataset_populator.new_dataset(history_id, content="second\n", wait=True)
            responses = [
                self.dataset_populator.run_tool(
                    "cat_data_and_sleep", {"input1": {"src": "hda", "id": dataset["id"]}, "sleep_time": 10}, history_id
                )
                for dataset in (first, second)
            ]
            job_ids = [response["jobs"][0]["id"] for response in responses]
            for job_id in job_ids:
                assert self.dataset_populator.wait_for_job(job_id, ok_states=["running"]) == "running"
            uuids = [self._job(job_id)["external_id"] for job_id in job_ids]
            assert len(set(uuids)) == 2
            assert [self._tapis_status(uuid) for uuid in uuids] == ["RUNNING", "RUNNING"]
            for job_id in job_ids:
                self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            contents = [
                self.dataset_populator.get_history_dataset_content(history_id, dataset=response["outputs"][0])
                for response in responses
            ]
            assert contents == ["first\n", "second\n"]
            persistence_directories = {
                os.path.join(self.jobs_directory, str(self._app.security.decode_id(job_id)), "_tapis", "persist")
                for job_id in job_ids
            }
            assert len(persistence_directories) == 2
            assert all(os.path.isdir(directory) for directory in persistence_directories)

    def test_kill_running_job(self):
        with self.dataset_populator.test_history() as history_id:
            job_id, uuid, _ = self._start_sleeping_job(history_id)
            self.dataset_populator.cancel_job(job_id).raise_for_status()
            assert self.dataset_populator.wait_for_job(job_id) == "deleted"
            self._wait_for_tapis_status(uuid, "CANCELLED")
            self._assert_runner_still_works(history_id)

    def test_stopped_job_is_cancelled_by_the_poll(self):
        with self.dataset_populator.test_history() as history_id:
            job_id, uuid, response = self._start_sleeping_job(history_id)
            # Straight to STOPPED, skipping the handler's stop_job, so the poll's own cancel runs.
            sa_session = self._app.model.session
            job = sa_session.get(model.Job, self._app.security.decode_id(job_id))
            assert job is not None
            job.set_state(model.Job.states.STOPPED)
            sa_session.commit()
            self._wait_for_tapis_status(uuid, "CANCELLED")
            # Unlike embedded Pulsar, which ends a stopped job ok with what it produced: the
            # killed wrapper left no Pulsar verdict or output listing, so the job fails with the reason.
            assert self.dataset_populator.wait_for_job(job_id) == "error", self._job(job_id)
            output = self.dataset_populator.get_history_dataset_details(
                history_id, dataset=response["outputs"][0], assert_ok=False
            )
            assert "Tapis job CANCELLED without a Pulsar status file" in output["misc_info"]
            self._assert_runner_still_works(history_id)

    def test_resubmitted_job_reruns_with_its_own_status(self):
        with self.dataset_populator.test_history() as history_id:
            # Exits 4 under pulsar_tapis_tool_error, then is resubmitted to an environment where it exits 0.
            response = self.dataset_populator.run_tool("exit_code_from_env", {"input": 5}, history_id)
            job_id = response["jobs"][0]["id"]
            # wait_for_job stops on "resubmitted", which lasts until the handler requeues the job.
            deadline = time.time() + 60
            while (state := self.dataset_populator.wait_for_job(job_id)) == "resubmitted":
                assert time.time() < deadline, "job was never requeued after its resubmission"
                time.sleep(0.5)
            assert state == "ok", self._job(job_id)
            job = self._job(job_id)
            assert job["exit_code"] == 0
            sa_session = self._app.model.session
            model_job = sa_session.get(model.Job, self._app.security.decode_id(job_id))
            assert model_job is not None
            sa_session.refresh(model_job)
            assert model_job.resubmission_count == 1
            # Same Galaxy job id, so same Pulsar directory: the status file there is the second attempt's.
            status_path = os.path.join(self.jobs_directory, str(model_job.id), "_tapis", "full_status.json")
            with open(status_path) as status_file:
                assert json.load(status_file)["tapis_job_uuid"] == job["external_id"]
            content = self.dataset_populator.get_history_dataset_content(history_id, dataset=response["outputs"][0])
            assert content == "Hello\n"

    def test_cancelled_outside_galaxy(self):
        with self.dataset_populator.test_history() as history_id:
            # A profiled tool, so only the synthesized exit code -- not stderr -- can fail it.
            job_id, uuid, response = self._start_running_job(history_id, "galaxy_json_sleep", {"sleep_time": 60})
            self._tapis().cancel_job(uuid, token=FAKE_ACCESS_TOKEN)
            assert self.dataset_populator.wait_for_job(job_id) == "error", self._job(job_id)
            job = self._job(job_id)
            assert job["exit_code"] not in (None, 0)
            output = self.dataset_populator.get_history_dataset_details(
                history_id, dataset=response["outputs"][0], assert_ok=False
            )
            assert output["state"] == "error"
            assert "Tapis job CANCELLED without a Pulsar status file" in output["misc_info"]
            self._assert_runner_still_works(history_id)

    def test_fake_token_never_leaves_galaxy(self):
        with self.dataset_populator.test_history() as history_id:
            self._assert_runner_still_works(history_id)
        token = FAKE_ACCESS_TOKEN.encode()
        for root, _, files in os.walk(self.jobs_directory):
            for name in files:
                path = os.path.join(root, name)
                if os.path.isfile(path):
                    with open(path, "rb") as fh:
                        assert token not in fh.read(), path
        jobs = self._app.model.session.scalars(select(model.Job)).all()
        assert jobs
        for job in jobs:
            assert FAKE_ACCESS_TOKEN not in json.dumps(job.destination_params or {}), job.id


class TestPulsarTapisLocalOutputsToWorkingDirectoryIntegration(PulsarTapisLocalTestCase):
    # Set globally, it used to finish jobs ok with empty datasets: the tool wrote into the remote
    # working/ while Galaxy collected Pulsar's empty placeholder from outputs/.
    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        config["outputs_to_working_directory"] = True

    def test_output_content_reaches_galaxy(self):
        with self.dataset_populator.test_history() as history_id:
            dataset = self.dataset_populator.new_dataset(history_id, content="real output\n", wait=True)
            response = self.dataset_populator.run_tool(
                "cat1", {"input1": {"src": "hda", "id": dataset["id"]}}, history_id
            )
            job_id = response["jobs"][0]["id"]
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            content = self.dataset_populator.get_history_dataset_content(history_id, dataset=response["outputs"][0])
            assert content == "real output\n"
            output = self.dataset_populator.get_history_dataset_details(history_id, dataset=response["outputs"][0])
            # The tool wrote into the remote outputs/, the only place Pulsar collects outputs from.
            remote_output = os.path.join(
                self.jobs_directory,
                str(self._app.security.decode_id(job_id)),
                "outputs",
                f"dataset_{output['uuid']}.dat",
            )
            with open(remote_output) as fh:
                assert fh.read() == "real output\n"

    def test_never_written_output(self):
        # The runner's default keeps outputs out of the working directory, so as without the setting:
        # Pulsar's touched placeholder comes back and the job is ok with an empty dataset.
        with self.dataset_populator.test_history() as history_id:
            response = self.dataset_populator.run_tool("conditional_name_digit_suffix", {}, history_id)
            job_id = response["jobs"][0]["id"]
            self.dataset_populator.wait_for_job(job_id, assert_ok=True)
            output = self.dataset_populator.get_history_dataset_details(history_id, dataset=response["outputs"][0])
            assert output["file_size"] == 0


class TestPulsarTapisLocalRestartIntegration(PulsarTapisLocalTestCase):
    def test_job_survives_galaxy_restart(self):
        history_id = self.dataset_populator.new_history()
        job_id, uuid, response = self._start_sleeping_job(history_id, sleep_time=20)
        assert self._tapis_status(uuid) == "RUNNING"
        self.restart()
        self.dataset_populator = DatasetPopulator(self.galaxy_interactor)
        self.dataset_populator.wait_for_job(job_id, assert_ok=True)
        assert self._tapis_status(uuid) == "FINISHED"
        content = self.dataset_populator.get_history_dataset_content(history_id, dataset=response["outputs"][0])
        assert content == "sleepy\n"

    def test_unrecorded_submission_is_adopted_after_restart(self):
        history_id = self.dataset_populator.new_history()
        # Long enough to still be running once Galaxy is back.
        job_id, uuid, response = self._start_sleeping_job(history_id, sleep_time=45)
        model_job_id = self._app.security.decode_id(job_id)

        def forget_external_id(config):
            self.handle_galaxy_config_kwds(config)
            # As if the handler stopped between submitting the Tapis job and recording its uuid.
            engine = create_engine(config["database_connection"])
            try:
                with engine.begin() as connection:
                    connection.execute(
                        update(model.Job).where(model.Job.id == model_job_id).values(job_runner_external_id=None)
                    )
            finally:
                engine.dispose()

        self.restart(handle_reconfig=forget_external_id)
        self.dataset_populator = DatasetPopulator(self.galaxy_interactor)
        self.dataset_populator.wait_for_job(job_id, assert_ok=True)
        # The running Tapis job was watched to the end, not submitted a second time.
        assert self._job(job_id)["external_id"] == uuid
        assert self._tapis_status(uuid) == "FINISHED"
        content = self.dataset_populator.get_history_dataset_content(history_id, dataset=response["outputs"][0])
        assert content == "sleepy\n"


instance = integration_util.integration_module_instance(TestPulsarTapisLocalIntegration)

test_tools = integration_util.integration_tool_runner(
    [
        "cat_default",
        "cat_user_defined",
        "collection_nested_default",
        "collection_creates_dynamic_nested_from_json",
        "composite",
        "simple_constructs",
        "multi_data_param",
        "output_filter",
        "vcf_bgzip_test",
        "environment_variables",
        "multi_output_assign_primary_ext_dbkey",
        "job_properties",
        "strict_shell",
        "tool_provided_metadata_9",
        "simple_constructs_y",
        "composite_output",
        "composite_output_tests",
        "detect_errors",
        "tool_directory_copy",
        "create_directory_index",
        "dataset_path",
        "directory_or_file_user_defined",
        "collection_split_on_column",
    ]
)
