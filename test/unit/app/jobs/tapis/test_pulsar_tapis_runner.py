"""The Pulsar runner over Tapis: params, per-user identity, and the paths that build clients."""

import base64
import json
import logging
import os
import queue
import traceback
from types import SimpleNamespace
from typing import (
    Any,
    cast,
)

import pytest
from pulsar.client.exceptions import PulsarClientTransportError
from sqlalchemy.exc import OperationalError

from galaxy import model
from galaxy.jobs.job_destination import JobDestination
from galaxy.jobs.runners import (
    AsynchronousJobState,
    BaseJobRunner,
    ContainerRequiredException,
    pulsar as pulsar_runner,
    pulsar_tapis as pulsar_tapis_runner,
)
from galaxy.jobs.runners.pulsar import PARAMETER_SPECIFICATION_IGNORED
from galaxy.jobs.runners.pulsar_tapis import PulsarTapisJobRunner
from galaxy.jobs.runners.util.tapis import testing
from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisClient,
    TapisTransientError,
)
from galaxy.jobs.runners.util.tapis.local_client import LocalTapisClient
from galaxy.jobs.runners.util.tapis.pulsar_client import (
    TapisPulsarClientManager,
    TapisPulsarJobClient,
)
from galaxy.jobs.runners.util.tapis.scratch import ScratchRootResolver
from galaxy.jobs.runners.util.tapis.tokens import (
    StaticMapTokenSource,
    TapisTokenError,
    UserTapisToken,
)
from galaxy.tool_util.deps.container_classes import SingularityContainer
from galaxy.tool_util.deps.containers import ContainerFinder
from galaxy.tool_util.deps.dependencies import (
    AppInfo,
    JobInfo,
    ToolInfo,
)
from galaxy.tool_util.deps.requirements import ContainerDescription

TOKEN = "SENTINEL_TOKEN_9b7c"
USERNAME = "alice"
EMAIL = "alice@example.org"
GALAXY_JOB_ID = 7
TAPIS_UUID = "0b1e5d6c-1111-2222-3333-444455556666-007"
JOBS_DIRECTORY = "/scratch/07/alice/galaxy/pulsar"
SCRATCH = "/scratch/07/alice"
SYSTEM = "galaxy-ls6"
VENV = "/work/01234/alice/ls6/galaxy-pulsar/venv-0.16.2"

RUNNER_PARAMS = dict(
    tapis_base_url="https://cfde.tapis.io",
    tapis_tenant="cfde",
    token_source="static",
    token_map=json.dumps({EMAIL: {"access_token": "unused", "tapis_username": USERNAME}}),
    exec_system_id=SYSTEM,
    generic_app_id="galaxy-pulsar-runner",
    generic_app_version="0.1",
    pulsar_venv=VENV,
    jobs_directory=JOBS_DIRECTORY,
    jobs_subdir="galaxy/pulsar",
    scratch_cache_path="/tmp/scratch-cache.json",
    tapis_client="http",
)


class FakeTokenSource:
    def __init__(self, error: Exception | None = None, token: str = TOKEN):
        self.error = error
        self.token = token
        self.users: list[Any] = []

    def get_user_token(self, user):
        self.users.append(user)
        if self.error:
            raise self.error
        return UserTapisToken(access_token=self.token, tapis_username=USERNAME)


class FakeResolver:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.calls: list[tuple[str, UserTapisToken]] = []

    def resolve(self, tapis_username, token):
        self.calls.append((tapis_username, token))
        if self.error:
            raise self.error
        return SCRATCH


class FakeTapisClient:
    """Just the Tapis calls polling, failing and stopping a job make."""

    def __init__(self, status="RUNNING", cancel_error: Exception | None = None, system: Any = None):
        self.status = status
        self.cancel_error = cancel_error
        self.system = system if system is not None else {"effectiveUserId": "${apiUserId}"}
        self.calls: list[tuple[Any, ...]] = []
        self.tokens: set[str] = set()
        self.files: dict[str, bytes] = {}
        # uuid -> full job record, for the jobs a tag search finds.
        self.jobs: dict[str, dict[str, Any]] = {}
        self.search_error: Exception | None = None

    def _record(self, token, *call):
        self.tokens.add(token)
        self.calls.append(call)

    def get_status(self, uuid, *, token):
        self._record(token, "get_status", uuid)
        return {"status": self.status}

    def get_job(self, uuid, *, token):
        self._record(token, "get_job", uuid)
        return self.jobs.get(uuid, {"lastMessage": "the scheduler reported NODE_FAIL"})

    def search_jobs_by_tag(self, tag, *, token):
        self._record(token, "search", tag)
        if self.search_error:
            raise self.search_error
        # Summaries, as Tapis returns them: no tags or directories.
        return [{"uuid": uuid, "status": job["status"]} for uuid, job in self.jobs.items()]

    def files_download(self, system_id, path, *, token):
        self._record(token, "download", path)
        if path in self.files:
            return self.files[path]
        raise TapisApiError(404, "file not found")

    def cancel_job(self, uuid, *, token):
        self._record(token, "cancel", uuid)
        if self.cancel_error:
            raise self.cancel_error

    def get_system(self, system_id, *, token):
        self._record(token, "get_system", system_id)
        if isinstance(self.system, Exception):
            raise self.system
        return self.system


def _app():
    return SimpleNamespace(
        config=SimpleNamespace(
            redact_email_in_job_name=True,
            galaxy_infrastructure_url="http://galaxy.example",
            metadata_strategy="directory",
        ),
        model=SimpleNamespace(context=None),
    )


def _runner(tapis=None, token_source=None, resolver=None, **overrides):
    params = {**RUNNER_PARAMS, **overrides}
    params = {key: value for key, value in params.items() if value is not None}
    runner: Any = PulsarTapisJobRunner(_app(), 1, **params)
    runner._token_source = token_source or FakeTokenSource()
    runner.scratch_resolver = resolver
    runner.client_manager = TapisPulsarClientManager(cast(Any, tapis or FakeTapisClient()))
    runner.work_queue = queue.Queue()
    return runner


class FakeJobWrapper:
    def __init__(self, tmp_path, destination_params=None, state=model.Job.states.RUNNING):
        self.job_id = GALAXY_JOB_ID
        self.state = state
        self.working_directory = str(tmp_path)
        self.job_destination = JobDestination(
            id="tapis", runner="pulsar_tapis", params=dict(destination_params or {}), env=[]
        )
        user = model.User(email=EMAIL)
        self.job = SimpleNamespace(
            id=GALAXY_JOB_ID,
            user=user,
            state=state,
            finished=False,
            resubmission_count=0,
            job_runner_external_id=TAPIS_UUID,
            destination_params=dict(destination_params or {}),
            get_external_output_metadata=lambda: [],
            get_command_line=lambda: "cat input.txt > output.txt",
        )
        self.job.get_job_runner_external_id = lambda: self.job.job_runner_external_id
        self.fail_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def get_job(self):
        return self.job

    def get_state(self):
        return self.state

    def get_id_tag(self):
        return str(self.job_id)

    def reclaim_ownership(self):
        pass

    def fail(self, *args, **kwds):
        self.fail_calls.append((args, kwds))


def _job_state(job_wrapper):
    return SimpleNamespace(
        job_id=TAPIS_UUID,
        job_wrapper=job_wrapper,
        job_destination=job_wrapper.job_destination,
        runner_state=None,
        runner_state_handled=False,
        stop_job=True,
        running=True,
    )


def _finished(runner):
    finished: list[Any] = []
    runner.mark_as_finished = finished.append
    return finished


def test_destination_defaults():
    assert PulsarTapisJobRunner.destination_defaults == {
        "default_file_action": "transfer",
        "rewrite_parameters": "true",
        "dependency_resolution": "none",
        "remote_metadata": "false",
        "remote_container_handling": "false",
        "outputs_to_working_directory": "false",
        "url": PARAMETER_SPECIFICATION_IGNORED,
        "private_token": PARAMETER_SPECIFICATION_IGNORED,
    }
    assert PulsarTapisJobRunner.runner_name == "PulsarTapisRunner"
    assert PulsarTapisJobRunner.use_mq is False
    assert PulsarTapisJobRunner.poll is True


def test_runner_params_accepted():
    runner = PulsarTapisJobRunner(_app(), 1, **RUNNER_PARAMS)
    assert isinstance(runner._token_source, StaticMapTokenSource)
    runner._init_client_manager()
    assert runner.pulsar_app is None
    assert isinstance(runner.client_manager, TapisPulsarClientManager)
    tapis = runner.client_manager.tapis_client
    assert isinstance(tapis, TapisClient)
    assert tapis.base_url == "https://cfde.tapis.io"
    assert tapis.tenant == "cfde"
    assert runner.scratch_resolver is None


def test_runner_params_still_reject_unknown_params():
    with pytest.raises(Exception, match="bogus_param"):
        PulsarTapisJobRunner(_app(), 1, bogus_param="x", **RUNNER_PARAMS)


@pytest.mark.parametrize("name,value", [("tapis_client", "carrier-pigeon"), ("token_source", "guess")])
def test_runner_params_are_validated(name, value):
    with pytest.raises(Exception, match=name):
        PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, name: value})


LOCAL_PARAMS = {
    key: value
    for key, value in {
        **RUNNER_PARAMS,
        "tapis_client": "local",
        "token_source": "fake",
        "tapis_base_url": None,
        "token_map": None,
    }.items()
    if value is not None
}


def test_fake_token_source_is_built():
    runner = PulsarTapisJobRunner(_app(), 1, **LOCAL_PARAMS)
    assert isinstance(runner._token_source, testing.FakeTokenSource)
    token = runner._token_source.get_user_token(model.User(email=EMAIL))
    assert token == UserTapisToken(access_token=testing.FAKE_ACCESS_TOKEN, tapis_username=testing.FAKE_TAPIS_USERNAME)


@pytest.mark.parametrize(
    "overrides",
    [
        # A fake token would go to a real tenant.
        {"token_source": "fake", "token_map": None},
        # A real user's token would go to a client that runs jobs on the Galaxy host.
        {"tapis_client": "local"},
    ],
)
def test_local_client_and_fake_token_source_only_come_together(overrides):
    params = {key: value for key, value in {**RUNNER_PARAMS, **overrides}.items() if value is not None}
    with pytest.raises(ValueError, match="tapis_client 'local'"):
        PulsarTapisJobRunner(_app(), 1, **params)


def test_unknown_token_source_is_refused():
    runner = PulsarTapisJobRunner(_app(), 1, **RUNNER_PARAMS)
    runner.tapis_params["token_source"] = "guess"
    with pytest.raises(ValueError, match="guess"):
        runner._build_token_source()


def test_local_client_is_built_with_galaxy_lib_on_the_wrapper_path():
    runner = PulsarTapisJobRunner(_app(), 1, **LOCAL_PARAMS)
    runner._init_client_manager()
    tapis = runner.client_manager.tapis_client
    assert isinstance(tapis, LocalTapisClient)
    # runners -> jobs -> galaxy -> lib
    galaxy_lib = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(pulsar_tapis_runner.__file__))))
    assert tapis.python_path == galaxy_lib
    assert runner.client_manager.wrapper_pythonpath == galaxy_lib


def test_http_client_puts_nothing_on_the_wrapper_path():
    runner = PulsarTapisJobRunner(_app(), 1, **RUNNER_PARAMS)
    runner._init_client_manager()
    assert runner.client_manager.wrapper_pythonpath is None


def test_runner_params_never_logged(caplog):
    with caplog.at_level(logging.DEBUG):
        PulsarTapisJobRunner(
            _app(),
            1,
            **{**RUNNER_PARAMS, "token_map": json.dumps({EMAIL: {"access_token": TOKEN, "tapis_username": USERNAME}})},
        )
    assert TOKEN not in caplog.text


class RecordingOIDCTokenSource:
    built: list[tuple[Any, ...]] = []

    def __init__(self, trans, authnz_manager, *, provider, tenant):
        self.built.append((trans, authnz_manager, provider, tenant))

    def get_user_token(self, user):
        return UserTapisToken(access_token=TOKEN, tapis_username=USERNAME)


def test_oidc_token_source_is_built_per_job(tmp_path, monkeypatch):
    monkeypatch.setattr(pulsar_tapis_runner, "OIDCTokenSource", RecordingOIDCTokenSource)
    monkeypatch.setattr(RecordingOIDCTokenSource, "built", [])
    params = {**RUNNER_PARAMS, "token_source": "oidc", "oidc_provider": "cfde-tapis"}
    del params["token_map"]
    runner: Any = PulsarTapisJobRunner(_app(), 1, **params)
    runner.app.authnz_manager = authnz_manager = object()
    runner.client_manager = TapisPulsarClientManager(cast(Any, FakeTapisClient()))
    job_wrapper = FakeJobWrapper(tmp_path)

    client = runner.get_client_from_wrapper(job_wrapper)

    assert client._identity.token == TOKEN
    ((trans, manager, provider, tenant),) = RecordingOIDCTokenSource.built
    assert trans.user is job_wrapper.job.user
    assert manager is authnz_manager
    assert (provider, tenant) == ("cfde-tapis", "cfde")


def test_oidc_token_source_needs_a_tenant_and_oidc(tmp_path):
    params = {**RUNNER_PARAMS, "token_source": "oidc"}
    with pytest.raises(ValueError, match="tapis_tenant"):
        PulsarTapisJobRunner(_app(), 1, **{**params, "tapis_tenant": ""})
    runner: Any = PulsarTapisJobRunner(_app(), 1, **params)
    with pytest.raises(RuntimeError, match="enable_oidc"):
        runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))


def _unsigned_jwt(claims):
    def segment(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{segment({'alg': 'none'})}.{segment(claims)}.sig"


def test_static_token_map_identity_reaches_the_client(tmp_path):
    access_token = _unsigned_jwt({"tapis/username": USERNAME, "tapis/tenant_id": "cfde"})
    token_map = json.dumps({EMAIL: {"access_token": access_token, "tapis_username": USERNAME}})
    runner: Any = PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, "token_map": token_map})
    runner.client_manager = TapisPulsarClientManager(cast(Any, FakeTapisClient()))

    client = runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))

    assert client._identity.token == access_token
    assert client._identity.username == USERNAME
    assert client._identity.jobs_directory == JOBS_DIRECTORY


def test_static_token_map_rejects_a_token_for_someone_else(tmp_path):
    access_token = _unsigned_jwt({"tapis/username": "mallory"})
    token_map = json.dumps({EMAIL: {"access_token": access_token, "tapis_username": USERNAME}})
    runner: Any = PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, "token_map": token_map})
    runner.client_manager = TapisPulsarClientManager(cast(Any, FakeTapisClient()))
    with pytest.raises(TapisTokenError, match=TapisTokenError.IDENTITY_MISMATCH):
        runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))


def test_client_gets_identity_and_jobs_directory(tmp_path):
    destination = {"tapis_job_params": {"maxMinutes": 10}}
    job_wrapper = FakeJobWrapper(tmp_path, destination)
    tokens = FakeTokenSource()
    runner = _runner(token_source=tokens)

    client = runner.get_client_from_wrapper(job_wrapper)

    assert isinstance(client, TapisPulsarJobClient)
    assert client._identity.token == TOKEN
    assert client._identity.username == USERNAME
    assert client._identity.jobs_directory == JOBS_DIRECTORY
    assert client.destination_params["jobs_directory"] == JOBS_DIRECTORY
    assert str(client.job_directory.path) == f"{JOBS_DIRECTORY}/{GALAXY_JOB_ID}"
    assert client.exec_system_id == SYSTEM
    assert client.app_id == "galaxy-pulsar-runner"
    assert client.app_version == "0.1"
    assert client.pulsar_venv == VENV
    assert client.tapis_job_params == {"maxMinutes": 10}
    assert client.resubmission_count == 0
    assert tokens.users == [job_wrapper.job.user]
    # The persisted destination is left alone.
    assert job_wrapper.job_destination.params == destination


def test_destination_params_override_runner_defaults(tmp_path):
    job_wrapper = FakeJobWrapper(tmp_path, {"exec_system_id": "other-system", "app_version": "0.2"})
    client = _runner().get_client_from_wrapper(job_wrapper)
    assert client.exec_system_id == "other-system"
    assert client.app_version == "0.2"
    assert client.app_id == "galaxy-pulsar-runner"


def test_jobs_directory_comes_from_the_scratch_resolver(tmp_path):
    resolver = FakeResolver()
    runner = _runner(resolver=resolver, jobs_directory=None)

    client = runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))

    assert client._identity.jobs_directory == f"{SCRATCH}/galaxy/pulsar"
    ((username, token),) = resolver.calls
    assert username == USERNAME
    assert isinstance(token, UserTapisToken)
    assert token.access_token == TOKEN


def test_explicit_jobs_directory_skips_the_resolver(tmp_path):
    resolver = FakeResolver()
    client = _runner(resolver=resolver).get_client_from_wrapper(FakeJobWrapper(tmp_path))
    assert client._identity.jobs_directory == JOBS_DIRECTORY
    assert resolver.calls == []


def test_no_jobs_directory_and_no_resolver_is_a_token_error(tmp_path):
    runner = _runner(jobs_directory=None)
    with pytest.raises(TapisTokenError, match="scratch_unresolved"):
        runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))


def test_get_client_requires_identity():
    with pytest.raises(ValueError, match="identity"):
        _runner().get_client({}, GALAXY_JOB_ID)


def test_identity_never_persisted(tmp_path, monkeypatch):
    original = {"tapis_job_params": {"maxMinutes": 10}}
    job_wrapper: Any = FakeJobWrapper(tmp_path, original)
    job_wrapper.remote_command_line = None
    job_wrapper.extra_filenames = []
    job_wrapper.guest_ports = []
    job_wrapper.app = _app()
    job_wrapper.environment_variables = []
    job_wrapper.tool_working_directory = str(tmp_path / "working")
    job_wrapper.job_io = SimpleNamespace(get_input_paths=lambda materialized: [])
    job_wrapper.tool = SimpleNamespace(job_directory_files=[], required_files=None, tool_dir=None, old_id=None)
    persisted = []
    job_wrapper.set_job_destination = lambda destination, external_id=None, flush=True, job=None: persisted.append(
        (destination, external_id)
    )
    runner = _runner()
    submitted = []

    def prepare_job(job_wrapper, job_destination):
        client = runner.get_client_from_wrapper(job_wrapper)
        # As PulsarJobRunner.__prepare_job does in rewrite_parameters mode.
        client.destination_params["rewrite_parameters"] = True
        return "echo hi", client, {"pulsar_version": "0.16.2"}, None, None, None

    def submit_job(client, client_job_description, remote_job_config):
        submitted.append(client)
        return TAPIS_UUID

    runner._PulsarJobRunner__prepare_job = prepare_job
    runner._PulsarJobRunner__client_outputs = lambda client, job_wrapper, version: None
    monkeypatch.setattr(pulsar_runner, "pulsar_submit_job", submit_job)

    runner.queue_job(job_wrapper)

    assert job_wrapper.fail_calls == []
    assert len(submitted) == 1 and submitted[0]._identity.token == TOKEN
    ((destination, external_id),) = persisted
    assert external_id == TAPIS_UUID
    assert destination is job_wrapper.job_destination
    assert TOKEN not in repr(destination.params)
    # Only what the destination declared, plus the runner's destination defaults.
    assert set(destination.params) == set(original) | {
        "default_file_action",
        "rewrite_parameters",
        "dependency_resolution",
        "remote_metadata",
        "remote_container_handling",
        "outputs_to_working_directory",
    }
    assert destination.params["rewrite_parameters"] == "true"
    assert runner.monitor_queue.get_nowait().job_id == TAPIS_UUID


def test_client_from_state_uses_external_id(tmp_path):
    job_wrapper = FakeJobWrapper(tmp_path, {"tapis_job_params": {}})
    tapis = FakeTapisClient(status="RUNNING")
    runner = _runner(tapis=tapis)
    job_state = _job_state(job_wrapper)

    client = runner.get_client_from_state(job_state)

    assert client.external_id == TAPIS_UUID
    assert client.job_id == str(GALAXY_JOB_ID)
    assert client._identity.token == TOKEN
    assert client.get_status() == "running"
    assert tapis.calls == [("get_status", TAPIS_UUID)]
    assert tapis.tokens == {TOKEN}
    assert job_state.job_destination.params == {"tapis_job_params": {}}


@pytest.mark.parametrize(
    "token_error,resolver_error",
    [
        (TapisTokenError(TapisTokenError.REFRESH_FAILED, "token refresh raised: boom"), None),
        (TapisTransientError(503, "service unavailable"), None),
        (None, TapisTokenError("scratch_unresolved", "probe job failed")),
        (None, TapisTransientError(0, "connection reset")),
        (None, OSError("scratch cache is unreadable")),
        (None, TapisApiError(403, "forbidden")),
    ],
    ids=["token", "token-transient", "resolver", "resolver-transient", "resolver-oserror", "resolver-api-error"],
)
def test_client_from_state_token_error_is_transport_error(tmp_path, token_error, resolver_error):
    runner = _runner(
        token_source=FakeTokenSource(token_error), resolver=FakeResolver(resolver_error), jobs_directory=None
    )
    job_state = _job_state(FakeJobWrapper(tmp_path))
    with pytest.raises(PulsarClientTransportError):
        runner.get_client_from_state(job_state)

    # So the poll keeps watching the job instead of finishing it.
    finished = _finished(runner)
    assert runner.check_watched_item_state(job_state) is job_state
    assert finished == []


def test_resolver_error_text_never_carries_the_token(tmp_path):
    runner = _runner(resolver=FakeResolver(ValueError(f"bad response for {TOKEN}")), jobs_directory=None)
    with pytest.raises(PulsarClientTransportError) as exc_info:
        runner.get_client_from_state(_job_state(FakeJobWrapper(tmp_path)))
    assert "scratch_unresolved" in str(exc_info.value)
    assert TOKEN not in str(exc_info.value)


def test_resolver_error_traceback_never_carries_the_token(tmp_path):
    runner = _runner(resolver=FakeResolver(ValueError(f"bad response for {TOKEN}")), jobs_directory=None)
    with pytest.raises(PulsarClientTransportError) as exc_info:
        runner.get_client_from_state(_job_state(FakeJobWrapper(tmp_path)))
    assert TOKEN not in "".join(traceback.format_exception(exc_info.value))


@pytest.mark.parametrize("token", [f"{TOKEN}\n", f" {TOKEN}", f"{TOKEN[:4]}\r\n{TOKEN[4:]}", f"{TOKEN}\x00"])
def test_token_unfit_for_a_header_is_a_token_error(tmp_path, token):
    runner = _runner(token_source=FakeTokenSource(token=token))
    with pytest.raises(TapisTokenError) as exc_info:
        runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))
    assert exc_info.value.code == TapisTokenError.NO_TOKEN
    assert TOKEN[4:] not in "".join(traceback.format_exception(exc_info.value))


def test_client_from_state_config_error_is_logged_and_finishes(tmp_path, caplog):
    runner = _runner(exec_system_id=None)
    job_state = _job_state(FakeJobWrapper(tmp_path))
    finished = _finished(runner)
    with caplog.at_level(logging.ERROR):
        assert runner.check_watched_item_state(job_state) is None
    assert finished == [job_state]
    assert "exec_system_id" in caplog.text
    assert TOKEN not in caplog.text


def test_stop_job_builds_client_with_identity(tmp_path):
    destination: dict[str, Any] = {"tapis_job_params": {}}
    job_wrapper = FakeJobWrapper(tmp_path, destination)
    tapis = FakeTapisClient()
    runner = _runner(tapis=tapis)

    runner.stop_job(job_wrapper)

    assert tapis.calls == [("cancel", TAPIS_UUID)]
    assert tapis.tokens == {TOKEN}
    assert job_wrapper.job.destination_params == destination


def test_stop_job_without_external_id_does_nothing(tmp_path):
    job_wrapper = FakeJobWrapper(tmp_path)
    job_wrapper.job.job_runner_external_id = None
    tokens = FakeTokenSource()
    tapis = FakeTapisClient()
    _runner(tapis=tapis, token_source=tokens).stop_job(job_wrapper)
    assert tapis.calls == [] and tokens.users == []


@pytest.mark.parametrize(
    "token_error,cancel_error,level",
    [
        (TapisTokenError(TapisTokenError.NO_LINKED_IDENTITY, "no Tapis identity"), None, logging.ERROR),
        (None, TapisApiError(400, "job is already in a terminal state"), logging.WARNING),
        (None, TapisTransientError(503, "service unavailable"), logging.ERROR),
        (TapisTransientError(503, "service unavailable"), None, logging.ERROR),
    ],
    ids=["token", "terminal", "transient", "token-transient"],
)
def test_stop_job_failures_are_logged_not_raised(tmp_path, caplog, token_error, cancel_error, level):
    runner = _runner(tapis=FakeTapisClient(cancel_error=cancel_error), token_source=FakeTokenSource(token_error))
    with caplog.at_level(logging.WARNING):
        runner.stop_job(FakeJobWrapper(tmp_path))
    (record,) = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert record.levelno == level
    assert TAPIS_UUID in caplog.text
    assert TOKEN not in caplog.text


def test_fail_job_after_failed_status_does_not_raise(tmp_path):
    # Tapis refuses to cancel the job fail_job stops first, since it already ended.
    tapis = FakeTapisClient(status="FAILED", cancel_error=TapisApiError(400, "job is already in a terminal state"))
    runner = _runner(tapis=tapis)
    finished = _finished(runner)
    job_wrapper = FakeJobWrapper(tmp_path)
    job_state = _job_state(job_wrapper)

    assert runner.check_watched_item_state(job_state) is None

    ((args, kwds),) = job_wrapper.fail_calls
    assert args[0].startswith("Tapis job FAILED without a Pulsar status file")
    assert kwds["exit_code"] == 1
    assert ("cancel", TAPIS_UUID) in tapis.calls
    assert finished == []


def test_stopped_job_tapis_will_not_cancel_is_finished_once_over(tmp_path):
    tapis = FakeTapisClient(status="FAILED", cancel_error=TapisApiError(400, "job is already in a terminal state"))
    runner = _runner(tapis=tapis)
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path, state=model.Job.states.STOPPED))

    assert runner.check_watched_item_state(job_state) is None
    assert finished == [job_state]


def test_stopped_job_tapis_will_not_cancel_while_running_stays_watched(tmp_path, caplog):
    tapis = FakeTapisClient(status="RUNNING", cancel_error=TapisApiError(403, "forbidden"))
    runner, clock = _polling_runner(tapis)
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path, state=model.Job.states.STOPPED))

    with caplog.at_level(logging.ERROR):
        assert runner.check_watched_item_state(job_state) is job_state
    assert finished == []
    assert "will retry" in caplog.text

    # Once Tapis reports the job over, the next poll finishes it.
    tapis.status = "FAILED"
    clock.now += 30
    assert runner.check_watched_item_state(job_state) is None
    assert finished == [job_state]


def test_stopped_job_cancel_transient_error_keeps_watching(tmp_path):
    tapis = FakeTapisClient(status="RUNNING", cancel_error=TapisTransientError(503, "service unavailable"))
    runner = _runner(tapis=tapis)
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path, state=model.Job.states.STOPPED))

    assert runner.check_watched_item_state(job_state) is job_state
    assert finished == []


def test_stopped_job_is_cancelled_and_finished(tmp_path):
    tapis = FakeTapisClient(status="RUNNING")
    runner = _runner(tapis=tapis)
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path, state=model.Job.states.STOPPED))

    assert runner.check_watched_item_state(job_state) is None
    assert ("cancel", TAPIS_UUID) in tapis.calls
    assert finished == [job_state]


def _queued_job_wrapper(tmp_path, destination_params=None):
    """A job reaching queue_job for the first time: no external id yet."""
    job_wrapper: Any = FakeJobWrapper(tmp_path, destination_params, state=model.Job.states.QUEUED)
    job_wrapper.app = _app()
    job_wrapper.tool = SimpleNamespace(old_id="cat1")
    job_wrapper.job.job_runner_external_id = None
    return job_wrapper


def _record_prepared_jobs(runner):
    """Stop queue_job at PulsarJobRunner's prepare step, recording who got there."""
    prepared: list[Any] = []

    def prepare_job(job_wrapper, job_destination):
        prepared.append(job_wrapper)
        return None, None, None, None, None, None

    runner._PulsarJobRunner__prepare_job = prepare_job
    return prepared


@pytest.mark.parametrize(
    "token_error,resolver_error,expected",
    [
        (
            TapisTokenError(TapisTokenError.NO_LINKED_IDENTITY, "no Tapis identity for alice@example.org"),
            None,
            "Link your TACC account",
        ),
        (None, OSError("scratch cache is unreadable"), "could not find your scratch directory"),
    ],
    ids=["token", "scratch"],
)
def test_token_failure_fails_job_readably(tmp_path, token_error, resolver_error, expected):
    job_wrapper = _queued_job_wrapper(tmp_path)
    tapis = FakeTapisClient()
    runner = _runner(
        tapis=tapis,
        token_source=FakeTokenSource(token_error),
        resolver=FakeResolver(resolver_error),
        jobs_directory=None,
    )

    runner.queue_job(job_wrapper)

    # Straight to the user, not the generic "Job failed" fail_job would show.
    ((args, kwds),) = job_wrapper.fail_calls
    assert expected in args[0]
    assert kwds == {}
    assert runner.work_queue.empty()
    assert tapis.calls == []


@pytest.mark.parametrize("value", [True, "true", "True"])
def test_explicit_outputs_to_working_directory_fails_job_readably(tmp_path, value):
    job_wrapper = _queued_job_wrapper(tmp_path, {"outputs_to_working_directory": value})
    tapis = FakeTapisClient()
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)

    runner.queue_job(job_wrapper)

    # Pulsar would collect nothing from where the tool writes, so the job must not run.
    method, job_state = runner.work_queue.get_nowait()
    assert method == runner.fail_job
    assert "outputs_to_working_directory" in job_state.fail_message
    assert prepared == []
    assert tapis.calls == []


@pytest.mark.parametrize("value", [False, "false", None])
def test_outputs_to_working_directory_off_still_queues(tmp_path, value):
    destination = {} if value is None else {"outputs_to_working_directory": value}
    job_wrapper = _queued_job_wrapper(tmp_path, destination)
    runner = _runner()
    prepared = _record_prepared_jobs(runner)

    runner.queue_job(job_wrapper)

    assert prepared == [job_wrapper]
    assert job_wrapper.job_destination.params["outputs_to_working_directory"] in (False, "false")


@pytest.mark.parametrize(
    "token_error,resolver_error,expected",
    [
        (TapisTransientError(503, "token endpoint unavailable"), None, "Tapis was unreachable"),
        (None, TapisTransientError(0, "connection reset"), "Tapis was unreachable"),
        (RuntimeError("token_source 'oidc' needs OIDC enabled in this Galaxy (enable_oidc)"), None, "enable_oidc"),
    ],
    ids=["token-transient", "resolver-transient", "oidc-off"],
)
def test_identity_failure_goes_through_fail_job(tmp_path, token_error, resolver_error, expected):
    destination = {"tapis_job_params": {"maxMinutes": 10}}
    job_wrapper = _queued_job_wrapper(tmp_path, destination)
    tapis = FakeTapisClient()
    runner = _runner(
        tapis=tapis,
        token_source=FakeTokenSource(token_error),
        resolver=FakeResolver(resolver_error),
        jobs_directory=None,
    )

    runner.queue_job(job_wrapper)

    # Through fail_job, with the job's real destination, so its resubmit rules can apply.
    assert job_wrapper.fail_calls == []
    method, job_state = runner.work_queue.get_nowait()
    assert method == runner.fail_job
    assert job_state.job_wrapper is job_wrapper
    assert job_state.job_destination is job_wrapper.job_destination
    assert expected in job_state.fail_message
    assert TOKEN not in job_state.fail_message
    assert tapis.calls == []


@pytest.mark.parametrize(
    "system",
    [
        {"effectiveUserId": "galaxy"},
        {"effectiveUserId": "${apiUserId}", "isDynamicEffectiveUser": "false"},
        TapisTransientError(503, "service unavailable"),
    ],
    ids=["static-user", "static-flag", "unreadable"],
)
def test_per_user_system_check_failure_readable(tmp_path, caplog, system):
    job_wrapper = _queued_job_wrapper(tmp_path, {"exec_system_id": "shared-system"})
    tapis = FakeTapisClient(system=system)
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)

    with caplog.at_level(logging.ERROR):
        runner.queue_job(job_wrapper)

    ((args, kwds),) = job_wrapper.fail_calls
    assert "misconfigured" in args[0] and "administrator" in args[0]
    assert prepared == []
    assert runner.work_queue.empty()
    # The destination's own system is the one checked, and nothing is staged on it.
    assert tapis.calls == [("get_system", "shared-system")]
    assert tapis.tokens == {TOKEN}
    assert "shared-system" in caplog.text
    assert TOKEN not in caplog.text


def test_per_user_system_check_passes_once_per_system(tmp_path):
    tapis = FakeTapisClient(system={"effectiveUserId": "alice", "isDynamicEffectiveUser": True})
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)
    first, second = _queued_job_wrapper(tmp_path), _queued_job_wrapper(tmp_path)

    runner.queue_job(first)
    runner.queue_job(second)

    assert prepared == [first, second]
    assert first.fail_calls == second.fail_calls == []
    assert [call for call in tapis.calls if call[0] == "get_system"] == [("get_system", SYSTEM)]


JOB_DIRECTORY = f"{JOBS_DIRECTORY}/{GALAXY_JOB_ID}"
# The README's example destination.
README_VOLUMES = (
    "$job_directory/tool_script.sh:ro,$job_directory/inputs:ro,$job_directory/configs:ro,"
    "$job_directory/unstructured:ro,$job_directory/outputs:rw,$tool_directory:ro,$working_directory:rw,"
    "$_GALAXY_JOB_TMP_DIR:rw"
)


def _container(volumes=None, container_id="docker://busybox:1.36", tool_data_path=None, **destination):
    job_info = JobInfo(
        working_directory=f"{JOB_DIRECTORY}/working",
        tool_directory=f"{JOB_DIRECTORY}/tool_files",
        job_directory=JOB_DIRECTORY,
        tmp_directory="/srv/galaxy/tmp",
        home_directory=None,
        job_directory_type="pulsar",
        output_paths=set(),
    )
    destination_info = dict(destination)
    if volumes is not None:
        destination_info["singularity_volumes"] = volumes
    return SingularityContainer(
        container_id, AppInfo(tool_data_path=tool_data_path), ToolInfo(), destination_info, job_info, None
    )


@pytest.mark.parametrize(
    "container,unreachable",
    [
        # Galaxy's defaults add host index directories even for a Pulsar job directory.
        (_container(tool_data_path="/srv/galaxy/tool-data"), ["/srv/galaxy/tool-data"]),
        (_container(README_VOLUMES, tool_data_path="/srv/galaxy/tool-data"), []),
        (_container(f"{README_VOLUMES},/cvmfs/data.galaxyproject.org/byhand:ro,$SCRATCH/refs:ro"), []),
        (_container("/tmp/apptainer-work:rw"), []),
        (_container("$job_directory/../../../etc:/etc:ro"), ["/scratch/07/alice/etc"]),
        (_container("/tmp/../srv/galaxy/tool-data:ro"), ["/srv/galaxy/tool-data"]),
        (_container("/tmpfoo:ro,/cvmfs-like/data:ro"), ["/tmpfoo", "/cvmfs-like/data"]),
        (_container("$tmp_directory:rw"), ["/srv/galaxy/tmp"]),
        (_container("tool-data:ro"), ["tool-data"]),
        # Not another job's directory either.
        (_container(f"{JOBS_DIRECTORY}/8/outputs:ro"), [f"{JOBS_DIRECTORY}/8/outputs"]),
        (
            _container(
                "/work/01234/shared/refs/hg38:ro,/work/01234/other:ro",
                tapis_allowed_bind_prefixes="/work/01234/shared/refs/,/corral/data",
            ),
            ["/work/01234/other"],
        ),
        (
            _container("/corral/data/x:ro", tapis_allowed_bind_prefixes=["/corral/data"]),
            [],
        ),
    ],
)
def test_bind_guard(container, unreachable):
    assert pulsar_tapis_runner.unreachable_container_binds(container, JOB_DIRECTORY) == unreachable


@pytest.mark.parametrize(
    "container_id,unreachable",
    [
        ("/srv/galaxy/images/busybox.sif", "/srv/galaxy/images/busybox.sif"),
        ("/cvmfs/singularity.galaxyproject.org/b/busybox:1.36", None),
        ("/cvmfs/../srv/busybox.sif", "/srv/busybox.sif"),
        # Pulled on the execution system, not read from a path.
        ("docker://quay.io/biocontainers/busybox:1.36", None),
    ],
)
def test_bind_guard_image(container_id, unreachable):
    container = _container(README_VOLUMES, container_id=container_id)
    assert pulsar_tapis_runner.unreachable_container_image(container, JOB_DIRECTORY) == unreachable


def test_bind_guard_fails_the_job_readably(tmp_path, monkeypatch):
    container = _container(tool_data_path="/srv/galaxy/tool-data")
    found = []

    def find_container(self, job_wrapper, **kwds):
        found.append(kwds)
        return container

    monkeypatch.setattr(BaseJobRunner, "_find_container", find_container)
    runner = _runner()
    job_wrapper = FakeJobWrapper(tmp_path)

    with pytest.raises(ContainerRequiredException) as exc_info:
        runner._find_container(job_wrapper, compute_job_directory=JOB_DIRECTORY)
    assert str(exc_info.value) == (
        "container binds reference paths that don't exist on the execution system: /srv/galaxy/tool-data"
    )

    container.destination_info["singularity_volumes"] = README_VOLUMES
    assert runner._find_container(job_wrapper, compute_job_directory=JOB_DIRECTORY) is container

    container.container_id = "/srv/galaxy/images/busybox.sif"
    with pytest.raises(ContainerRequiredException) as exc_info:
        runner._find_container(job_wrapper, compute_job_directory=JOB_DIRECTORY)
    assert str(exc_info.value) == (
        "the container image path doesn't exist on the execution system: /srv/galaxy/images/busybox.sif"
    )

    monkeypatch.setattr(BaseJobRunner, "_find_container", lambda self, job_wrapper, **kwds: None)
    assert runner._find_container(job_wrapper, compute_job_directory=JOB_DIRECTORY) is None


def _container_job_wrapper(destination_params):
    tool = SimpleNamespace(
        containers=[ContainerDescription("quay.io/biocontainers/busybox:1.36", type="docker")],
        requirements=[],
        requires_galaxy_python_environment=False,
        docker_env_pass_through=[],
        environment_variables=[],
        id="cat1",
        version="1.0",
        profile=24.0,
        tool_dir="/srv/galaxy/tools/filters",
    )
    containers: list[Any] = []
    job_wrapper = SimpleNamespace(
        tool=tool,
        home_target=None,
        guest_ports=None,
        working_directory="/srv/galaxy/jobs/7",
        tool_working_directory="/srv/galaxy/jobs/7/working",
        tmp_directory=lambda: None,
        home_directory=lambda: None,
        job_destination=JobDestination(id="tapis_ls6", runner="pulsar_tapis", params=destination_params),
        set_container=containers.append,
        requires_containerization=False,
    )
    return job_wrapper, containers


@pytest.mark.parametrize(
    "volumes,expected",
    [
        (None, "container binds reference paths that don't exist on the execution system: /srv/galaxy/tool-data"),
        (README_VOLUMES, None),
    ],
    ids=["galaxy-defaults", "readme-volumes"],
)
def test_bind_guard_through_galaxys_container_lookup(volumes, expected):
    # Galaxy's own resolver and default volumes, as a destination from the README sets them up.
    destination_params: dict[str, Any] = {
        "singularity_enabled": True,
        "container_resolvers": [{"type": "explicit_singularity"}],
    }
    if volumes is not None:
        destination_params["singularity_volumes"] = volumes
    runner = _runner()
    runner.app.container_finder = ContainerFinder(AppInfo(tool_data_path="/srv/galaxy/tool-data"))
    runner.app.object_store = None
    job_wrapper, containers = _container_job_wrapper(destination_params)

    directories = dict(
        compute_working_directory=f"{JOB_DIRECTORY}/working",
        compute_tool_directory=f"{JOB_DIRECTORY}/tool_files",
        compute_job_directory=JOB_DIRECTORY,
    )
    if expected is None:
        container = runner._find_container(job_wrapper, **directories)
        assert container.container_id == "docker://quay.io/biocontainers/busybox:1.36"
        assert "/srv/galaxy" not in container.containerize_command("true")
    else:
        with pytest.raises(ContainerRequiredException) as exc_info:
            runner._find_container(job_wrapper, **directories)
        assert str(exc_info.value) == expected
        # Galaxy found the container; the guard is what refused it.
        assert len(containers) == 1


def test_bind_guard_leaves_remote_container_handling_to_launch(tmp_path, monkeypatch):
    container = _container(tool_data_path="/srv/galaxy/tool-data")
    monkeypatch.setattr(BaseJobRunner, "_find_container", lambda self, job_wrapper, **kwds: container)
    job_wrapper = FakeJobWrapper(tmp_path, {"remote_container_handling": "true"})
    # launch() refuses container_info with its own message, which names the setting to change.
    assert _runner()._find_container(job_wrapper) is container


def test_bind_guard_checks_the_image_path_the_far_side_gets():
    container = _container(README_VOLUMES, container_id="/srv/galaxy/images/busybox.sif")
    rewrites = {"/srv/galaxy/images/busybox.sif": "/cvmfs/singularity.galaxyproject.org/b/busybox:1.36"}
    compute_environment: Any = SimpleNamespace(container_path_rewrite=rewrites.get)
    assert pulsar_tapis_runner.unreachable_container_image(container, JOB_DIRECTORY, compute_environment) is None
    compute_environment.container_path_rewrite = lambda path: None
    assert (
        pulsar_tapis_runner.unreachable_container_image(container, JOB_DIRECTORY, compute_environment)
        == "/srv/galaxy/images/busybox.sif"
    )


CONTROL_DIRECTORY = f"{JOB_DIRECTORY}/_tapis"
LAUNCH_PATH = f"{CONTROL_DIRECTORY}/pulsar_launch.json"
ORPHAN_UUID = "9f3c2a10-aaaa-bbbb-cccc-ddddeeeeffff-007"


def _tapis_job(status="RUNNING", attempt=0, exec_dir=CONTROL_DIRECTORY):
    return {
        "status": status,
        "tags": [f"galaxy-job:{GALAXY_JOB_ID}", f"galaxy-attempt:{attempt}"],
        "execSystemExecDir": exec_dir,
    }


def _orphaned(jobs, launched=True):
    """Tapis as a handler restart leaves it: maybe a launch file, and the jobs tagged for this Galaxy job."""
    tapis = FakeTapisClient()
    if launched:
        tapis.files[LAUNCH_PATH] = b"{}"
    tapis.jobs = dict(jobs)
    return tapis


def _record_persisted(job_wrapper):
    persisted: list[tuple[Any, Any]] = []
    job_wrapper.set_job_destination = lambda destination, external_id=None, flush=True, job=None: persisted.append(
        (destination, external_id)
    )
    return persisted


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "BLOCKED"])
def test_orphan_adopted_not_resubmitted(tmp_path, status):
    tapis = _orphaned({ORPHAN_UUID: _tapis_job(status)})
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path, {"tapis_job_params": {"maxMinutes": 10}})
    persisted = _record_persisted(job_wrapper)

    runner.queue_job(job_wrapper)

    assert job_wrapper.fail_calls == []
    # Nothing staged or submitted: the job is just watched again.
    assert prepared == []
    assert [call[0] for call in tapis.calls] == ["get_system", "download", "search", "get_job"]
    ((destination, external_id),) = persisted
    assert external_id == ORPHAN_UUID
    # Recorded as a fresh submit would have recorded it.
    assert destination.params["remote_metadata"] == "false"
    assert TOKEN not in repr(destination.params)
    job_state = runner.monitor_queue.get_nowait()
    assert job_state.job_id == ORPHAN_UUID
    assert job_state.job_wrapper is job_wrapper
    assert job_wrapper.command_line == "cat input.txt > output.txt"
    assert ("search", f"galaxy-job:{GALAXY_JOB_ID}") in tapis.calls
    assert tapis.tokens == {TOKEN}


@pytest.mark.parametrize(
    "jobs,launched",
    [
        ({ORPHAN_UUID: _tapis_job()}, False),
        ({ORPHAN_UUID: _tapis_job("FINISHED")}, True),
        ({ORPHAN_UUID: _tapis_job("CANCELLED")}, True),
        # A resubmission shares the directory and job tag with the attempt before it.
        ({ORPHAN_UUID: _tapis_job(attempt=1)}, True),
        # Another Galaxy's job with the same id, in its own directory.
        ({ORPHAN_UUID: _tapis_job(exec_dir="/scratch/07/alice/other-galaxy/7/_tapis")}, True),
        ({}, True),
    ],
    ids=["never-launched", "finished", "cancelled", "other-attempt", "other-directory", "no-match"],
)
def test_orphan_check_submits_when_nothing_live_was_launched(tmp_path, jobs, launched):
    tapis = _orphaned(jobs, launched=launched)
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path)

    runner.queue_job(job_wrapper)

    assert prepared == [job_wrapper]
    assert job_wrapper.fail_calls == []
    assert runner.monitor_queue.empty()
    if not launched:
        assert not [call for call in tapis.calls if call[0] == "search"]


@pytest.mark.parametrize(
    "job",
    [_tapis_job(attempt=1), _tapis_job(exec_dir="/scratch/07/alice/other-galaxy/7/_tapis")],
    ids=["other-attempt", "other-directory"],
)
def test_live_job_left_unadopted_is_logged(tmp_path, caplog, job):
    runner = _runner(tapis=_orphaned({ORPHAN_UUID: job}))
    _record_prepared_jobs(runner)

    with caplog.at_level(logging.WARNING):
        runner.queue_job(_queued_job_wrapper(tmp_path))

    # Something live carries this job's tag; an admin should hear about it before it's resubmitted.
    (record,) = [record for record in caplog.records if ORPHAN_UUID in record.getMessage()]
    assert record.levelno == logging.WARNING
    assert TOKEN not in caplog.text


def test_live_job_left_alone_when_terminal_is_not_logged(tmp_path, caplog):
    runner = _runner(tapis=_orphaned({ORPHAN_UUID: _tapis_job("FAILED", attempt=1)}))
    _record_prepared_jobs(runner)
    with caplog.at_level(logging.WARNING):
        runner.queue_job(_queued_job_wrapper(tmp_path))
    assert ORPHAN_UUID not in caplog.text


@pytest.mark.parametrize("exec_dir", [f"{CONTROL_DIRECTORY}/", f"{JOBS_DIRECTORY}//{GALAXY_JOB_ID}/./_tapis"])
def test_orphan_directory_compared_normalized(tmp_path, exec_dir):
    runner = _runner(tapis=_orphaned({ORPHAN_UUID: _tapis_job(exec_dir=exec_dir)}))
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path)
    persisted = _record_persisted(job_wrapper)

    runner.queue_job(job_wrapper)

    assert prepared == []
    assert [external_id for _, external_id in persisted] == [ORPHAN_UUID]


def test_orphan_check_skipped_for_a_recorded_job(tmp_path):
    tapis = _orphaned({ORPHAN_UUID: _tapis_job()})
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path)
    job_wrapper.job.job_runner_external_id = TAPIS_UUID

    runner.queue_job(job_wrapper)

    assert prepared == [job_wrapper]
    assert [call for call in tapis.calls if call[0] != "get_system"] == []


@pytest.mark.parametrize("state", [model.Job.states.DELETED, model.Job.states.NEW])
def test_orphan_check_only_for_a_queued_job(tmp_path, state):
    tapis = _orphaned({ORPHAN_UUID: _tapis_job()})
    tokens = FakeTokenSource()
    runner = _runner(tapis=tapis, token_source=tokens)
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path)
    job_wrapper.state = state
    persisted = _record_persisted(job_wrapper)

    runner.queue_job(job_wrapper)

    # Left to PulsarJobRunner as it always was; a deleted job is never adopted.
    assert prepared == [job_wrapper]
    assert persisted == []
    assert runner.monitor_queue.empty()
    assert tapis.calls == [] and tokens.users == []


@pytest.mark.parametrize(
    "search_error",
    [TapisTransientError(503, "service unavailable"), TapisApiError(400, "bad search")],
    ids=["transient", "api-error"],
)
def test_orphan_check_failure_fails_closed(tmp_path, caplog, search_error):
    tapis = _orphaned({})
    tapis.search_error = search_error
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path)

    runner.queue_job(job_wrapper)

    # Not knowing is not permission to submit a second, charged job.
    assert prepared == []
    ((args, kwds),) = job_wrapper.fail_calls
    assert "could not confirm" in args[0]
    assert runner.monitor_queue.empty()
    assert TOKEN not in caplog.text


def test_two_live_orphans_are_not_adopted(tmp_path):
    other = "11111111-2222-3333-4444-555555555555-007"
    tapis = _orphaned({ORPHAN_UUID: _tapis_job(), other: _tapis_job("QUEUED")})
    runner = _runner(tapis=tapis)
    prepared = _record_prepared_jobs(runner)
    job_wrapper = _queued_job_wrapper(tmp_path)

    runner.queue_job(job_wrapper)

    assert prepared == []
    ((args, kwds),) = job_wrapper.fail_calls
    assert ORPHAN_UUID in args[0] and other in args[0]
    assert runner.monitor_queue.empty()


def test_scratch_resolver_is_built_when_jobs_directory_is_unset(tmp_path):
    cache = str(tmp_path / "scratch.json")
    runner = PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, "jobs_directory": None, "scratch_cache_path": cache})
    runner._init_client_manager()

    assert isinstance(runner.scratch_resolver, ScratchRootResolver)
    assert runner.scratch_resolver._cache_path == cache
    assert runner.scratch_resolver._client is runner.client_manager.tapis_client
    assert runner.scratch_resolver._exec_system_id == SYSTEM


def test_scratch_cache_path_defaults_under_galaxy_data_dir(tmp_path):
    app = _app()
    app.config.data_dir = str(tmp_path)
    runner = PulsarTapisJobRunner(app, 1, **{**RUNNER_PARAMS, "jobs_directory": None, "scratch_cache_path": None})
    runner._init_client_manager()

    resolver: Any = runner.scratch_resolver
    assert resolver is not None
    assert resolver._cache_path == str(tmp_path / "tapis_scratch_roots.json")


def test_jobs_directory_uses_the_normalized_jobs_subdir(tmp_path):
    runner = _runner(resolver=FakeResolver(), jobs_directory=None, jobs_subdir="/galaxy/pulsar/")

    client = runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))

    assert client._identity.jobs_directory == f"{SCRATCH}/galaxy/pulsar"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _status_calls(tapis):
    return [call for call in tapis.calls if call[0] == "get_status"]


def _polling_runner(tapis, **overrides):
    runner = _runner(tapis=tapis, **overrides)
    runner._clock = clock = FakeClock()
    return runner, clock


def test_status_poll_interval_defaults_to_30_seconds():
    assert _runner().tapis_params["tapis_status_poll_interval"] == 30


def test_status_poll_interval_has_a_floor_for_real_tenants():
    with pytest.raises(ValueError, match="tapis_status_poll_interval"):
        PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, "tapis_status_poll_interval": "4"})


def test_status_poll_skips_tapis_within_the_interval(tmp_path):
    tapis = FakeTapisClient(status="RUNNING")
    runner, clock = _polling_runner(tapis)
    job_state = _job_state(FakeJobWrapper(tmp_path))

    assert runner.check_watched_item_state(job_state) is job_state
    assert len(_status_calls(tapis)) == 1
    clock.now += 29
    assert runner.check_watched_item_state(job_state) is job_state
    assert len(_status_calls(tapis)) == 1

    clock.now += 1
    assert runner.check_watched_item_state(job_state) is job_state
    assert len(_status_calls(tapis)) == 2


def test_status_poll_notices_the_end_after_one_interval(tmp_path):
    tapis = FakeTapisClient(status="RUNNING")
    runner, clock = _polling_runner(tapis, tapis_status_poll_interval="10")
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path))
    runner.check_watched_item_state(job_state)

    tapis.status = "CANCELLED"
    clock.now += 9
    assert runner.check_watched_item_state(job_state) is job_state
    assert finished == []
    clock.now += 1
    assert runner.check_watched_item_state(job_state) is None
    assert finished == [job_state]


def test_status_poll_interval_is_per_job(tmp_path):
    tapis = FakeTapisClient(status="RUNNING")
    runner, clock = _polling_runner(tapis)
    first = _job_state(FakeJobWrapper(tmp_path))
    second_wrapper = FakeJobWrapper(tmp_path)
    second_wrapper.job_id = GALAXY_JOB_ID + 1
    second = _job_state(second_wrapper)

    runner.check_watched_item_state(first)
    clock.now += 20
    # Polling one job just now doesn't hold back another that's due.
    runner.check_watched_item_state(second)
    runner.check_watched_item_state(first)
    assert len(_status_calls(tapis)) == 2
    clock.now += 10
    runner.check_watched_item_state(first)
    runner.check_watched_item_state(second)
    assert len(_status_calls(tapis)) == 3


def test_status_poll_waits_out_the_interval_after_a_transient_error(tmp_path):
    tapis = FakeTapisClient(status="RUNNING")
    runner, clock = _polling_runner(tapis, token_source=FakeTokenSource(TapisTransientError(503, "unavailable")))
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path))

    assert runner.check_watched_item_state(job_state) is job_state
    runner._token_source = FakeTokenSource()
    clock.now += 5
    assert runner.check_watched_item_state(job_state) is job_state
    assert _status_calls(tapis) == []
    clock.now += 25
    assert runner.check_watched_item_state(job_state) is job_state
    assert len(_status_calls(tapis)) == 1
    assert finished == []


class FlakyStatusTapisClient(FakeTapisClient):
    """The status read fails transiently a set number of times, then works."""

    def __init__(self, failures=1, **kwds):
        super().__init__(**kwds)
        self.failures = failures

    def get_status(self, uuid, *, token):
        if self.failures:
            self.failures -= 1
            self._record(token, "get_status", uuid)
            raise TapisTransientError(503, "service unavailable")
        return super().get_status(uuid, token=token)


class FlakyTokenSource(FakeTokenSource):
    def __init__(self, failures=1):
        super().__init__()
        self.failures = failures

    def get_user_token(self, user):
        if self.failures:
            self.failures -= 1
            raise TapisTokenError(TapisTokenError.REFRESH_FAILED, "token refresh raised: timeout")
        return super().get_user_token(user)


def _with_complete_status_file(tapis):
    tapis.files[f"{CONTROL_DIRECTORY}/full_status.json"] = json.dumps(
        {"status": "complete", "tapis_job_uuid": TAPIS_UUID, "returncode": 0}
    ).encode()
    return tapis


def _finishing_job_state(job_wrapper):
    job_wrapper.app = _app()
    job_wrapper.tool = SimpleNamespace(old_id="cat1")
    job_state = AsynchronousJobState(
        job_wrapper=job_wrapper, job_destination=job_wrapper.job_destination, job_id=TAPIS_UUID
    )
    job_state.running = True
    return job_state


@pytest.mark.parametrize("flaky", ["status", "token"])
def test_finish_keeps_watching_through_a_transient_error(tmp_path, flaky):
    tapis = _with_complete_status_file(
        FlakyStatusTapisClient(status="FINISHED") if flaky == "status" else FakeTapisClient(status="FINISHED")
    )
    token_source = FlakyTokenSource() if flaky == "token" else None
    runner, clock = _polling_runner(tapis, token_source=token_source)
    job_wrapper = FakeJobWrapper(tmp_path)
    job_state = _finishing_job_state(job_wrapper)

    runner.finish_job(job_state)

    # Tapis said the job ended; one failed read afterwards mustn't fail a job that ran.
    assert job_wrapper.fail_calls == []
    assert runner.monitor_queue.get_nowait() is job_state
    # Watched again, but not polled again straight away.
    finished = _finished(runner)
    assert runner.check_watched_item_state(job_state) is job_state
    assert finished == []
    clock.now += 30
    assert runner.check_watched_item_state(job_state) is None
    assert finished == [job_state]


def test_finish_hands_its_checked_client_to_pulsar(tmp_path, monkeypatch):
    tapis = _with_complete_status_file(FakeTapisClient(status="FINISHED"))
    tokens = FakeTokenSource()
    runner = _runner(tapis=tapis, token_source=tokens)
    seen = []

    def finish_job(self, job_state):
        calls_before = len(tapis.calls)
        status = self.get_client_from_state(job_state).full_status()["status"]
        seen.append((status, len(tapis.calls) - calls_before, len(tokens.users)))

    monkeypatch.setattr(pulsar_runner.PulsarJobRunner, "finish_job", finish_job)
    runner.finish_job(_finishing_job_state(FakeJobWrapper(tmp_path)))

    # Pulsar's finish path reads the status already fetched, as the same user, with no new calls.
    assert seen == [("complete", 0, 1)]
    # And only for that one finish.
    runner.get_client_from_state(_job_state(FakeJobWrapper(tmp_path)))
    assert len(tokens.users) == 2


def test_far_side_stopping_short_fails_the_job_with_its_reason(tmp_path):
    tapis = FakeTapisClient(status="FAILED", cancel_error=TapisApiError(400, "job is already in a terminal state"))
    tapis.files[f"{CONTROL_DIRECTORY}/full_status.json"] = json.dumps(
        {"status": "preprocessing", "tapis_job_uuid": TAPIS_UUID, "returncode": None}
    ).encode()
    tapis.files[f"{CONTROL_DIRECTORY}/wrapper_error.txt"] = (
        b"--- submit.log ---\nJSONDecodeError: Unterminated string\n"
    )
    runner = _runner(tapis=tapis)
    job_wrapper = FakeJobWrapper(tmp_path)

    assert runner.check_watched_item_state(_job_state(job_wrapper)) is None

    ((args, kwds),) = job_wrapper.fail_calls
    assert "'preprocessing'" in args[0]
    assert "JSONDecodeError: Unterminated string" in kwds["tool_stderr"]


class SwitchableTokenSource(FakeTokenSource):
    """Fails with ``error`` while it is set."""

    def get_user_token(self, user):
        self.users.append(user)
        if self.error:
            raise self.error
        return UserTapisToken(access_token=TOKEN, tapis_username=USERNAME)


REFRESH_FAILED = TapisTokenError(TapisTokenError.REFRESH_FAILED, "requires re-authentication")


def test_token_error_grace_defaults_to_six_hours():
    assert _runner().tapis_params["tapis_token_error_grace"] == 21600


def test_lasting_token_error_fails_the_job_after_the_grace(tmp_path):
    tapis = FakeTapisClient(status="RUNNING")
    runner, clock = _polling_runner(tapis, token_source=SwitchableTokenSource(REFRESH_FAILED))
    runner.tapis_params["tapis_token_error_grace"] = 600
    job_wrapper = FakeJobWrapper(tmp_path)
    job_state = _job_state(job_wrapper)

    assert runner.check_watched_item_state(job_state) is job_state
    clock.now += 570
    assert runner.check_watched_item_state(job_state) is job_state
    assert job_wrapper.fail_calls == []

    clock.now += 30
    assert runner.check_watched_item_state(job_state) is None
    ((args, _),) = job_wrapper.fail_calls
    assert "could not be refreshed" in args[0]
    assert TOKEN not in args[0]


def test_token_error_grace_restarts_after_a_good_token(tmp_path):
    tokens = SwitchableTokenSource(REFRESH_FAILED)
    runner, clock = _polling_runner(FakeTapisClient(status="RUNNING"), token_source=tokens)
    runner.tapis_params["tapis_token_error_grace"] = 600
    job_wrapper = FakeJobWrapper(tmp_path)
    job_state = _job_state(job_wrapper)

    runner.check_watched_item_state(job_state)
    clock.now += 300
    tokens.error = None
    assert runner.check_watched_item_state(job_state) is job_state
    tokens.error = REFRESH_FAILED
    clock.now += 300
    assert runner.check_watched_item_state(job_state) is job_state
    clock.now += 570
    assert runner.check_watched_item_state(job_state) is job_state
    assert job_wrapper.fail_calls == []


def test_transient_errors_keep_a_job_watched_past_the_token_grace(tmp_path):
    tokens = SwitchableTokenSource(TapisTransientError(503, "service unavailable"))
    runner, clock = _polling_runner(FakeTapisClient(status="RUNNING"), token_source=tokens)
    runner.tapis_params["tapis_token_error_grace"] = 600
    job_wrapper = FakeJobWrapper(tmp_path)
    job_state = _job_state(job_wrapper)

    for _ in range(30):
        assert runner.check_watched_item_state(job_state) is job_state
        clock.now += 60
    assert job_wrapper.fail_calls == []


def test_expired_token_is_a_token_error(tmp_path):
    access_token = _unsigned_jwt({"tapis/username": USERNAME, "exp": 1000})
    token_map = json.dumps({EMAIL: {"access_token": access_token, "tapis_username": USERNAME}})
    runner: Any = PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, "token_map": token_map})
    runner.client_manager = TapisPulsarClientManager(cast(Any, FakeTapisClient()))
    with pytest.raises(TapisTokenError, match="expired"):
        runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))


def _cancel_calls(tapis):
    return [call for call in tapis.calls if call[0] == "cancel"]


def test_failed_cancel_is_retried_on_a_later_monitor_tick(tmp_path, caplog):
    tapis = FakeTapisClient(cancel_error=TapisTransientError(503, "service unavailable"))
    runner, clock = _polling_runner(tapis)
    job_wrapper = FakeJobWrapper(tmp_path, state=model.Job.states.DELETED)

    with caplog.at_level(logging.ERROR):
        runner.stop_job(job_wrapper)
        runner.check_watched_items()
    assert len(_cancel_calls(tapis)) == 1

    clock.now += 30
    with caplog.at_level(logging.ERROR):
        runner.check_watched_items()
    assert len(_cancel_calls(tapis)) == 2
    assert len([record for record in caplog.records if record.levelno == logging.ERROR]) == 2

    tapis.cancel_error = None
    clock.now += 30
    runner.check_watched_items()
    assert len(_cancel_calls(tapis)) == 3
    clock.now += 30
    runner.check_watched_items()
    assert len(_cancel_calls(tapis)) == 3
    assert TOKEN not in caplog.text


def test_cancel_retry_stops_when_tapis_says_the_job_is_over(tmp_path):
    tapis = FakeTapisClient(cancel_error=TapisTransientError(503, "service unavailable"))
    runner, clock = _polling_runner(tapis)
    runner.stop_job(FakeJobWrapper(tmp_path, state=model.Job.states.DELETED))

    tapis.cancel_error = TapisApiError(400, "job is already in a terminal state")
    for _ in range(3):
        clock.now += 30
        runner.check_watched_items()
    assert len(_cancel_calls(tapis)) == 2


def test_cancel_retry_gives_up_after_an_hour(tmp_path, caplog):
    tapis = FakeTapisClient(cancel_error=TapisTransientError(503, "service unavailable"))
    runner, clock = _polling_runner(tapis)
    runner.stop_job(FakeJobWrapper(tmp_path, state=model.Job.states.DELETED))

    with caplog.at_level(logging.ERROR):
        for _ in range(200):
            clock.now += 30
            runner.check_watched_items()
    # Once a poll interval for an hour from the first try, then no more.
    assert len(_cancel_calls(tapis)) == 3600 // 30
    assert "giving up" in caplog.text


def test_database_error_finding_the_token_keeps_the_job_watched(tmp_path):
    # OIDC tokens are read through the user's social_auth rows.
    error = OperationalError("SELECT ...", {}, Exception("server closed the connection unexpectedly"))
    runner = _runner(token_source=FakeTokenSource(error))
    finished = _finished(runner)
    job_state = _job_state(FakeJobWrapper(tmp_path))

    assert runner.check_watched_item_state(job_state) is job_state
    assert finished == []


def test_queue_job_resolves_the_owners_token_once(tmp_path):
    tokens = FakeTokenSource()
    runner = _runner(token_source=tokens)
    clients: list[Any] = []

    def prepare_job(job_wrapper, job_destination):
        clients.append(runner.get_client_from_wrapper(job_wrapper))
        return None, None, None, None, None, None

    runner._PulsarJobRunner__prepare_job = prepare_job
    job_wrapper = _queued_job_wrapper(tmp_path)

    runner.queue_job(job_wrapper)

    # An OIDC token source refreshes on each call; the preflight's identity is reused.
    assert len(tokens.users) == 1
    (client,) = clients
    assert client._identity.token == TOKEN
    # Only while that queue_job call runs.
    runner.get_client_from_wrapper(job_wrapper)
    assert len(tokens.users) == 2


def test_far_side_stopping_short_with_file_listings_keeps_its_reason(tmp_path):
    # A real Pulsar status lists the job's files, which sends the failure through staging.
    tapis = FakeTapisClient(status="FAILED")
    tapis.files[f"{CONTROL_DIRECTORY}/full_status.json"] = json.dumps(
        {
            "status": "preprocessing",
            "tapis_job_uuid": TAPIS_UUID,
            "returncode": None,
            "metadata_directory_contents": [],
            "outputs_directory_contents": [],
        }
    ).encode()
    tapis.files[f"{CONTROL_DIRECTORY}/wrapper_error.txt"] = (
        b"--- submit.log ---\nJSONDecodeError: Unterminated string\n"
    )
    runner = _runner(tapis=tapis)
    job_state = _job_state(FakeJobWrapper(tmp_path))
    staged: list[Any] = []
    runner._fail_staged_job = lambda job_state, full_status: staged.append((job_state.fail_message, full_status))

    assert runner.check_watched_item_state(job_state) is None
    function, queued_state = runner.work_queue.get_nowait()
    function(queued_state)

    ((message, full_status),) = staged
    assert "'preprocessing'" in message
    assert "JSONDecodeError: Unterminated string" in full_status["stderr"]


def test_cancel_retry_never_cancels_a_later_attempt(tmp_path):
    tapis = FakeTapisClient(cancel_error=TapisTransientError(503, "service unavailable"))
    runner, clock = _polling_runner(tapis)
    job_wrapper = FakeJobWrapper(tmp_path, state=model.Job.states.DELETED)
    runner.stop_job(job_wrapper)

    # fail_job stops a job before its resubmit rules run; the next attempt has its own Tapis job.
    job_wrapper.job.job_runner_external_id = ORPHAN_UUID
    tapis.cancel_error = None
    clock.now += 30
    runner.check_watched_items()

    assert _cancel_calls(tapis) == [("cancel", TAPIS_UUID), ("cancel", TAPIS_UUID)]


def test_cancel_retry_error_does_not_stop_polling(tmp_path, caplog):
    tapis = FakeTapisClient(cancel_error=TapisTransientError(503, "service unavailable"))
    runner, clock = _polling_runner(tapis)
    job_wrapper = FakeJobWrapper(tmp_path, state=model.Job.states.DELETED)
    runner.stop_job(job_wrapper)
    watched = _job_state(FakeJobWrapper(tmp_path))
    watched.job_wrapper.job_id = GALAXY_JOB_ID + 1
    runner.watched = [watched]

    def broken_get_job():
        raise RuntimeError("database went away")

    job_wrapper.get_job = broken_get_job  # type: ignore[method-assign]
    clock.now += 30
    with caplog.at_level(logging.ERROR):
        runner.check_watched_items()
    assert len(_status_calls(tapis)) == 1
    assert "database went away" in caplog.text


@pytest.mark.parametrize("expires_at,expired", [("2001-01-01T00:00:00Z", True), ("2999-01-01T00:00:00+00:00", False)])
def test_static_token_map_expiry_strings_are_read(tmp_path, expires_at, expired):
    access_token = _unsigned_jwt({"tapis/username": USERNAME})
    token_map = json.dumps(
        {EMAIL: {"access_token": access_token, "tapis_username": USERNAME, "expires_at": expires_at}}
    )
    runner: Any = PulsarTapisJobRunner(_app(), 1, **{**RUNNER_PARAMS, "token_map": token_map})
    runner.client_manager = TapisPulsarClientManager(cast(Any, FakeTapisClient()))
    if expired:
        with pytest.raises(TapisTokenError, match="expired"):
            runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))
    else:
        assert runner.get_client_from_wrapper(FakeJobWrapper(tmp_path))._identity.token == access_token
