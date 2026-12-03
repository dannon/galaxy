"""Tests for galaxy.jobs.runners.tapis.

The pure helpers (request rendering, the poll-tick planner, the remote layout,
scheduler-option normalization, token-error messaging) are tested directly. Runner
tests construct the real runner via ``__new__`` to skip the heavy base
``__init__`` and drive ``check_watched_item`` / ``queue_job``, with support
modules faked by patching names on the runner module.
"""

import json
import os
import types
from datetime import (
    datetime,
    timedelta,
    UTC,
)
from typing import Any

import pytest

from galaxy import model
from galaxy.jobs.runners import (
    JobState,
    tapis as runner_module,
)
from galaxy.jobs.runners.tapis import (
    _job_name,
    _posix_join,
    build_remote_layout,
    find_unmapped_local_paths,
    plan_watch_action,
    ReconcileUnavailable,
    remote_tmp_dir_creation_statement,
    render_tapis_request,
    rewrite_command_paths,
    TapisJobRunner,
    token_error_message,
    WatchAction,
)
from galaxy.jobs.runners.util.tapis.manifest import (
    ExpectedOutputKind,
    MANIFEST_FILENAME,
    RemoteLayout,
    StagedFile,
    StagedFileRole,
    TapisJobManifest,
)
from galaxy.jobs.runners.util.tapis.request_params import (
    normalize_scheduler_options,
    WRAPPER_APP_ARG_NAME,
)
from galaxy.jobs.runners.util.tapis.systems import PerUserSystemError
from galaxy.jobs.runners.util.tapis.tokens import (
    TapisTokenError,
    UserTapisToken,
)

# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


def _layout(root="/scratch/alice/galaxy/7-0"):
    # staged/ and job/ are siblings under the per-job root (see RemoteLayout).
    staged_dir = _posix_join(root, "staged")
    real_job_dir = _posix_join(root, "job")
    return RemoteLayout(
        job_dir=real_job_dir,
        staged_dir=staged_dir,
        working_dir=_posix_join(real_job_dir, "working"),
        outputs_dir=_posix_join(real_job_dir, "outputs"),
        metadata_dir=_posix_join(real_job_dir, "metadata"),
        configs_dir=_posix_join(staged_dir, "configs"),
        tools_dir=_posix_join(staged_dir, "tool_files"),
        tmp_dir=_posix_join(staged_dir, "tmp"),
    )


def _manifest():
    layout = _layout()
    m = TapisJobManifest(
        galaxy_job_id=7,
        attempt=0,
        tapis_tenant="cwic",
        tapis_username="alice",
        exec_system_id="cwic-exec-ls6",
        staging_system_id="cwic-staging",
        dataset_store_system_id="cwic-galaxy-store",
        archive_system_id="cwic-galaxy-store",
        archive_system_dir="galaxy-archive/7-0",
        remote=layout,
    )
    # An input dataset staged from the static store (CE would record this).
    m.add_staged_file(
        StagedFile(
            role=StagedFileRole.INPUT_DATASET,
            local_path="/galaxy/objects/dataset_1.dat",
            tapis_source_url="tapis://cwic-galaxy-store/objects/dataset_1.dat",
            remote_path=_posix_join(layout.working_dir, "dataset_1.dat"),
            dataset_id=1,
        )
    )
    # A control file (wrapper) uploaded as the user to the staging system.
    m.add_staged_file(
        StagedFile(
            role=StagedFileRole.WRAPPER,
            local_path="/local/job_work/7/galaxy_7.sh",
            tapis_source_url="tapis://cwic-staging/scratch/alice/galaxy/7-0/galaxy_7.sh",
            remote_path=_posix_join(layout.job_dir, "galaxy_7.sh"),
        )
    )
    return m.seal()


def _file_inputs_from_manifest(manifest):
    """Mirror the Stager contract: staged files -> Tapis fileInputs entries."""
    return [
        {"name": f"in{i}", "sourceUrl": sf.tapis_source_url, "targetPath": sf.remote_path}
        for i, sf in enumerate(manifest.staged_files)
    ]


# ---------------------------------------------------------------------------
# Pure: request rendering
# ---------------------------------------------------------------------------


def test_render_request_shape_and_fileinputs_derive_from_manifest():
    manifest = _manifest()
    file_inputs = _file_inputs_from_manifest(manifest)
    request = render_tapis_request(
        manifest,
        file_inputs,
        app_id="galaxy-zip-launcher",
        app_version="1.0",
        wrapper_remote_path="/scratch/alice/galaxy/7-0/galaxy_7.sh",
        job_name="galaxy-7-0",
        tags=["galaxy-job:7", "galaxy-attempt:0"],
        log_config={"stdoutFilename": "galaxy_7.o", "stderrFilename": "galaxy_7.e"},
    )

    assert request["appId"] == "galaxy-zip-launcher"
    assert request["appVersion"] == "1.0"
    assert request["jobType"] == "BATCH"
    assert request["execSystemId"] == "cwic-exec-ls6"
    # exec+input root at staged/; only job/ (the output dir) is archived.
    assert request["execSystemExecDir"] == manifest.remote.input_root
    assert request["execSystemInputDir"] == manifest.remote.input_root
    assert request["execSystemOutputDir"] == manifest.remote.job_dir
    assert request["archiveSystemId"] == "cwic-galaxy-store"
    assert request["archiveSystemDir"] == "galaxy-archive/7-0"
    assert request["tags"] == ["galaxy-job:7", "galaxy-attempt:0"]

    pset = request["parameterSet"]
    assert pset["appArgs"] == [{"name": "wrapperPath", "arg": "/scratch/alice/galaxy/7-0/galaxy_7.sh"}]
    assert pset["logConfig"] == {"stdoutFilename": "galaxy_7.o", "stderrFilename": "galaxy_7.e"}

    # Every fileInput derives from a manifest staged file (source + target).
    staged_sources = {sf.tapis_source_url: sf.remote_path for sf in manifest.staged_files}
    assert request["fileInputs"]
    for fi in request["fileInputs"]:
        assert fi["sourceUrl"] in staged_sources
        assert fi["targetPath"] == staged_sources[fi["sourceUrl"]]
    # The static-store input specifically is present.
    assert any(fi["sourceUrl"] == "tapis://cwic-galaxy-store/objects/dataset_1.dat" for fi in request["fileInputs"])


def test_render_request_resources_included_only_when_present():
    manifest = _manifest()
    base_kwargs: dict[str, Any] = dict(
        app_id="a",
        app_version="1",
        wrapper_remote_path="/w",
        job_name="n",
        tags=[],
        log_config={},
    )
    empty = render_tapis_request(manifest, [], resources={"nodeCount": None, "memoryMB": None}, **base_kwargs)
    for key in ("nodeCount", "coresPerNode", "memoryMB", "maxMinutes", "execSystemLogicalQueue"):
        assert key not in empty

    filled = render_tapis_request(
        manifest,
        [],
        resources={
            "nodeCount": 1,
            "coresPerNode": 8,
            "memoryMB": 16000,
            "maxMinutes": 60,
            "execSystemLogicalQueue": "normal",
        },
        **base_kwargs,
    )
    assert filled["nodeCount"] == 1
    assert filled["coresPerNode"] == 8
    assert filled["memoryMB"] == 16000
    assert filled["maxMinutes"] == 60
    assert filled["execSystemLogicalQueue"] == "normal"


def test_render_request_sends_no_archive_filter_by_default():
    # An EMPTY archiveFilter is what preserves Tapis' cheap single-element
    # whole-subtree archive transfer; any non-empty filter degrades archiving to
    # one transfer element per file. Keeping staged inputs out of the archive is
    # now structural (the staged/ vs job/ split), not glob-based.
    manifest = _manifest()
    request = render_tapis_request(
        manifest,
        [],
        app_id="a",
        app_version="1",
        wrapper_remote_path="/w",
        job_name="n",
        tags=[],
        log_config={},
    )
    assert "archiveFilter" not in request["parameterSet"]


def test_render_request_archives_only_the_job_dir_not_staged_inputs():
    # The load-bearing guarantee: execSystemOutputDir (the archived tree) must be
    # a SIBLING of the staged dir, so datasets, configs and env-var files (which
    # can carry tokens) are never copied into the Galaxy-owned archive store.
    manifest = _manifest()
    request = render_tapis_request(
        manifest,
        [],
        app_id="a",
        app_version="1",
        wrapper_remote_path="/w",
        job_name="n",
        tags=[],
        log_config={},
    )
    staged = request["execSystemInputDir"]
    archived = request["execSystemOutputDir"]
    assert request["execSystemExecDir"] == staged
    assert archived != staged
    assert not archived.startswith(staged.rstrip("/") + "/")
    assert not staged.startswith(archived.rstrip("/") + "/")


# ---------------------------------------------------------------------------
# Pure: poll-tick planning (terminal routing)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,expected",
    [
        ("PENDING", WatchAction.KEEP),
        ("STAGING_INPUTS", WatchAction.KEEP),
        ("QUEUED", WatchAction.KEEP),
        ("RUNNING", WatchAction.RUNNING),
        ("ARCHIVING", WatchAction.RUNNING),
        ("BLOCKED", WatchAction.KEEP),
        ("PAUSED", WatchAction.KEEP),
        ("FINISHED", WatchAction.FINISH),
    ],
)
def test_plan_watch_action_lifecycle(status, expected):
    plan = plan_watch_action({"status": status}, already_running=False)
    assert plan.action == expected


def test_plan_watch_action_running_sets_running_flag():
    plan = plan_watch_action({"status": "RUNNING"}, already_running=False)
    assert plan.action == WatchAction.RUNNING
    assert plan.running is True


def test_plan_watch_action_tool_error_finishes_via_tool_check():
    # A wrapper that ran and exited non-zero must go through the finish path.
    plan = plan_watch_action({"status": "FAILED", "condition": "JOB_REMOTE_OUTCOME_ERROR"}, already_running=True)
    assert plan.action == WatchAction.FINISH


def test_plan_watch_action_infra_failure_fails():
    plan = plan_watch_action({"status": "FAILED", "condition": "JOB_LAUNCH_FAILURE"}, already_running=True)
    assert plan.action == WatchAction.FAIL
    assert plan.runner_state is None


def test_plan_watch_action_walltime_maps_to_resubmit_state():
    plan = plan_watch_action({"status": "FAILED", "condition": "SCHEDULER_TIMEOUT"}, already_running=True)
    assert plan.action == WatchAction.FAIL
    assert plan.runner_state == "WALLTIME_REACHED"


def test_plan_watch_action_oom_maps_to_memory_state():
    plan = plan_watch_action({"status": "FAILED", "condition": "SCHEDULER_OUT_OF_MEMORY"}, already_running=True)
    assert plan.action == WatchAction.FAIL
    assert plan.runner_state == "MEMORY_LIMIT_REACHED"


def test_plan_watch_action_cancelled():
    plan = plan_watch_action({"status": "CANCELLED", "condition": "CANCELLED_BY_USER"}, already_running=True)
    assert plan.action == WatchAction.CANCELLED


def test_plan_watch_action_unknown_status_keeps_watching():
    assert plan_watch_action({"status": "SOME_NEW_STATE"}, already_running=False).action == WatchAction.KEEP
    assert plan_watch_action({}, already_running=False).action == WatchAction.KEEP
    assert plan_watch_action(None, already_running=True).action == WatchAction.KEEP


# ---------------------------------------------------------------------------
# Pure: layout / helpers / token messaging
# ---------------------------------------------------------------------------


def test_build_remote_layout_from_template():
    layout = build_remote_layout(
        "/scratch/{tapis_username}/galaxy/{galaxy_job_id}-{attempt}",
        tapis_username="bob",
        galaxy_job_id=42,
        attempt=1,
    )
    # The template names the per-job ROOT; staged/ and job/ hang off it.
    assert layout.staged_dir == "/scratch/bob/galaxy/42-1/staged"
    assert layout.job_dir == "/scratch/bob/galaxy/42-1/job"
    assert layout.working_dir == "/scratch/bob/galaxy/42-1/job/working"
    assert layout.outputs_dir == "/scratch/bob/galaxy/42-1/job/outputs"
    assert layout.tools_dir == "/scratch/bob/galaxy/42-1/staged/tool_files"
    assert layout.input_root == layout.staged_dir
    assert layout.sep == "/"


def test_relative_job_root_template_is_rejected():
    # Layout paths are embedded verbatim in the command line, which runs after
    # `cd working` -- a relative root would silently point every path (inputs,
    # outputs, the exit code file) somewhere under the working directory.
    with pytest.raises(ValueError, match="absolute"):
        build_remote_layout("galaxy/jobs/{galaxy_job_id}-{attempt}", tapis_username="bob", galaxy_job_id=42, attempt=1)


def test_normalize_scheduler_options_forms():
    assert normalize_scheduler_options(None) is None
    assert normalize_scheduler_options("") is None
    assert normalize_scheduler_options("--partition=normal, --account=ABC") == [
        {"name": "opt0", "arg": "--partition=normal"},
        {"name": "opt1", "arg": "--account=ABC"},
    ]
    assert normalize_scheduler_options(["-A xyz"]) == [{"name": "opt0", "arg": "-A xyz"}]


def test_job_name_sanitized_and_bounded():
    name = _job_name("g/12:3", 0)
    assert " " not in name and "/" not in name and ":" not in name
    assert len(name) <= 64


# ---------------------------------------------------------------------------
# Per-user systems: refuse to submit unless Tapis will run the job as the user
# ---------------------------------------------------------------------------


class _SystemsClient:
    def __init__(self, systems):
        self.systems = systems
        self.lookups = []

    def get_system(self, system_id, *, token):
        self.lookups.append(system_id)
        system = self.systems[system_id]
        if isinstance(system, Exception):
            raise system
        return system


def _systems_runner(systems):
    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    runner.exec_system_id = "exec"
    runner.staging_system_id = "staging"
    runner.client = _SystemsClient(systems)
    runner._per_user_systems = set()
    return runner


def _user_token():
    return UserTapisToken(access_token="jwt", tapis_username="alice")


def test_per_user_systems_are_accepted_and_remembered():
    runner = _systems_runner(
        {"exec": {"effectiveUserId": "${apiUserId}"}, "staging": {"effectiveUserId": "${apiUserId}"}}
    )

    runner._require_per_user_systems(_user_token())
    runner._require_per_user_systems(_user_token())

    assert sorted(runner.client.lookups) == ["exec", "staging"]


def test_a_static_effective_user_is_refused():
    # A static effectiveUserId runs every user's job as one host account --
    # exactly the separation this runner exists to provide.
    runner = _systems_runner({"exec": {"effectiveUserId": "galaxy"}, "staging": {"effectiveUserId": "${apiUserId}"}})

    with pytest.raises(PerUserSystemError, match="exec"):
        runner._require_per_user_systems(_user_token())
    assert "exec" not in runner._per_user_systems


@pytest.mark.parametrize("flag", [True, "true"])
def test_the_dynamic_flag_is_trusted_over_a_resolved_user(flag):
    # Live Tapis resolves ${apiUserId} to the caller even with
    # resolveEffectiveUser=false; isDynamicEffectiveUser still tells the truth.
    # A select= read returns the flag as a string.
    resolved = {"effectiveUserId": "alice", "isDynamicEffectiveUser": flag}
    runner = _systems_runner({"exec": resolved, "staging": resolved})

    runner._require_per_user_systems(_user_token())

    assert runner._per_user_systems == {"exec", "staging"}


@pytest.mark.parametrize("flag", [False, "false"])
def test_a_static_flag_is_refused_whatever_the_user_field_says(flag):
    runner = _systems_runner(
        {
            "exec": {"effectiveUserId": "${apiUserId}", "isDynamicEffectiveUser": flag},
            "staging": {"effectiveUserId": "${apiUserId}"},
        }
    )

    with pytest.raises(PerUserSystemError, match="exec"):
        runner._require_per_user_systems(_user_token())


def test_an_unreadable_system_is_refused_not_assumed():
    runner = _systems_runner({"exec": RuntimeError("503"), "staging": {"effectiveUserId": "${apiUserId}"}})

    with pytest.raises(PerUserSystemError, match="exec"):
        runner._require_per_user_systems(_user_token())


def test_token_error_message_actionable_per_code():
    assert "link" in token_error_message(TapisTokenError(TapisTokenError.NO_LINKED_IDENTITY, "x")).lower()
    assert "expired" in token_error_message(TapisTokenError(TapisTokenError.REFRESH_FAILED, "x")).lower()
    assert "log in again" in token_error_message(TapisTokenError(TapisTokenError.IDENTITY_MISMATCH, "x")).lower()
    msg = token_error_message(TapisTokenError(TapisTokenError.NO_CREDENTIAL, "x", system_id="ls6"))
    assert "ls6" in msg


# ---------------------------------------------------------------------------
# check_watched_item routing (no sibling modules needed)
# ---------------------------------------------------------------------------


def _bare_runner():

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    runner.poll_interval = 0.0
    calls = {"finished": 0, "failed": 0}
    runner.mark_as_finished = lambda ajs: calls.__setitem__("finished", calls["finished"] + 1)
    runner.mark_as_failed = lambda ajs: calls.__setitem__("failed", calls["failed"] + 1)
    return runner, calls


class _FakeServiceSource:
    def get_service_token(self):
        return types.SimpleNamespace(access_token="svc-token")


class _FakeStatusClient:
    def __init__(self, payload):
        self.payload = payload
        self.seen_token = None

    def get_status(self, uuid, *, token):
        self.seen_token = token
        return self.payload


def _fake_ajs(job_wrapper, running=False):
    return types.SimpleNamespace(
        tapis_uuid="uuid-1",
        job_id="uuid-1",
        running=running,
        next_poll_at=None,
        stop_job=True,
        runner_state=None,
        fail_message=None,
        last_tapis_status=None,
        job_wrapper=job_wrapper,
    )


def test_check_watched_item_finished_marks_finished():

    runner, calls = _bare_runner()
    runner.service_token_source = _FakeServiceSource()
    runner.client = _FakeStatusClient({"status": "FINISHED"})
    jw = types.SimpleNamespace(get_id_tag=lambda: "1", get_state=lambda: model.Job.states.OK)
    ajs = _fake_ajs(jw)

    result = runner.check_watched_item(ajs)
    assert result is None
    assert calls["finished"] == 1
    assert runner.client.seen_token == "svc-token"  # polled with the service token
    assert ajs.last_tapis_status == "FINISHED"


def test_check_watched_item_infra_failure_marks_failed_with_runner_state():

    runner, calls = _bare_runner()
    runner.service_token_source = _FakeServiceSource()
    runner.client = _FakeStatusClient({"status": "FAILED", "condition": "SCHEDULER_TIMEOUT"})
    jw = types.SimpleNamespace(get_id_tag=lambda: "1", get_state=lambda: model.Job.states.RUNNING)
    ajs = _fake_ajs(jw, running=True)

    result = runner.check_watched_item(ajs)
    assert result is None
    assert calls["failed"] == 1
    assert ajs.stop_job is False  # already terminal remotely
    assert ajs.runner_state == JobState.runner_states.WALLTIME_REACHED


def test_check_watched_item_running_changes_state_and_keeps_watching():

    runner, _ = _bare_runner()
    runner.service_token_source = _FakeServiceSource()
    runner.client = _FakeStatusClient({"status": "RUNNING"})
    changed = []
    jw = types.SimpleNamespace(
        get_id_tag=lambda: "1",
        get_state=lambda: model.Job.states.QUEUED,
        change_state=lambda state: changed.append(state),
    )
    ajs = _fake_ajs(jw, running=False)

    result = runner.check_watched_item(ajs)
    assert result is ajs
    assert ajs.running is True
    assert changed == [model.Job.states.RUNNING]


def test_check_watched_item_backoff_skips_poll():

    runner, calls = _bare_runner()
    runner.service_token_source = _FakeServiceSource()
    runner.client = _FakeStatusClient({"status": "FINISHED"})
    jw = types.SimpleNamespace(get_id_tag=lambda: "1")
    ajs = _fake_ajs(jw)
    ajs.next_poll_at = datetime.now(UTC) + timedelta(seconds=60)

    result = runner.check_watched_item(ajs)
    assert result is ajs
    assert calls["finished"] == 0  # did not poll or finish


# ---------------------------------------------------------------------------
# queue_job token-error path (surface faked)
# ---------------------------------------------------------------------------


def _install_fake_surface(monkeypatch, *, supported=True, reasons=None):
    decision = types.SimpleNamespace(supported=supported, reasons=reasons or [])
    fake = types.SimpleNamespace(check_supported=lambda job_wrapper: decision)
    monkeypatch.setattr(runner_module, "surface", fake)
    return fake


class _RaisingTokenSource:
    def get_user_token(self, user):
        raise TapisTokenError(TapisTokenError.NO_LINKED_IDENTITY, "no identity")


def test_queue_job_token_error_fails_with_actionable_message(monkeypatch):

    _install_fake_surface(monkeypatch, supported=True)

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    runner._token_source_kind = "static"
    runner._static_token_source = _RaisingTokenSource()

    failures = []
    jw = types.SimpleNamespace(
        get_id_tag=lambda: "1",
        get_state=lambda: model.Job.states.QUEUED,
        get_job=lambda: types.SimpleNamespace(id=1, user=types.SimpleNamespace(email="a@b.c")),
        outputs_to_working_directory=True,
        fail=lambda message, **kw: failures.append(message),
    )

    runner.queue_job(jw)
    assert len(failures) == 1
    assert "TACC" in failures[0]


def test_queue_job_unsupported_surface_fails(monkeypatch):

    _install_fake_surface(monkeypatch, supported=False, reasons=["CWL tools are not supported"])

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    failures = []
    jw = types.SimpleNamespace(
        get_id_tag=lambda: "1",
        get_state=lambda: model.Job.states.QUEUED,
        fail=lambda message, **kw: failures.append(message),
    )
    runner.queue_job(jw)
    assert len(failures) == 1
    assert "CWL" in failures[0]


# ---------------------------------------------------------------------------
# full dry_run (siblings faked)
# ---------------------------------------------------------------------------


class _FakeStager:
    def build_file_inputs(self, manifest):
        return [
            {"name": f"in{i}", "sourceUrl": sf.tapis_source_url, "targetPath": sf.remote_path}
            for i, sf in enumerate(manifest.staged_files)
        ]


class _FakeSubmitClient:
    def __init__(self):
        self.submitted = []

    def submit_job(self, request, *, token):  # must NOT be called under dry_run
        self.submitted.append(request)
        return {"uuid": "should-not-happen"}


def _install_fake_compute_environment(monkeypatch):
    class _FakeCE:
        # Records an input dataset on construction, standing in for the rewrite
        # callbacks the real CE fires during job_wrapper.prepare().
        def __init__(self, job_wrapper, manifest, layout):
            manifest.add_staged_file(
                StagedFile(
                    role=StagedFileRole.INPUT_DATASET,
                    local_path="/galaxy/objects/dataset_1.dat",
                    tapis_source_url="tapis://cwic-galaxy-store/objects/dataset_1.dat",
                    remote_path=_posix_join(layout.working_dir, "dataset_1.dat"),
                    dataset_id=1,
                )
            )

    monkeypatch.setattr(runner_module, "TapisComputeEnvironment", _FakeCE)


def _dry_run_job(monkeypatch, tmp_path, *, job_script="#!/bin/sh\nrun-the-tool\n", fail=None):
    _install_fake_surface(monkeypatch, supported=True)
    _install_fake_compute_environment(monkeypatch)
    build_command_kwargs = {}

    def fake_build_command(*args, **kwargs):
        build_command_kwargs.update(kwargs)
        return "run-the-tool"

    monkeypatch.setattr(runner_module, "build_command", fake_build_command, raising=True)

    work = tmp_path / "job_work"
    work.mkdir()

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    runner.tenant = "cwic"
    runner.exec_system_id = "cwic-exec-ls6"
    runner.staging_system_id = "cwic-staging"
    runner.dataset_store_system_id = "cwic-galaxy-store"
    runner.archive_system_id = "cwic-galaxy-store"
    runner.archive_dir_template = None
    runner.app_id = "galaxy-zip-launcher"
    runner.app_version = "1.0"
    runner.remote_job_root_template = "/scratch/{tapis_username}/galaxy/{galaxy_job_id}-{attempt}"
    runner.dry_run = True
    runner.adopt_orphaned_submissions = False
    runner.job_type = "BATCH"
    runner.external_metadata = True
    runner.poll_interval = 15.0
    runner.grant_policy = "lease"
    runner.service_account = "galaxy-svc"
    runner._token_source_kind = "static"
    runner._static_token_source = types.SimpleNamespace(
        get_user_token=lambda user: UserTapisToken(access_token="jwt", tapis_username="alice")
    )
    runner.client = _FakeSubmitClient()
    runner.stager = _FakeStager()

    # Stub the Galaxy-heavy internals queue_job calls after prepare().
    runner._find_container = lambda *a, **k: None
    job_file_kwargs: dict[str, Any] = {}

    def fake_get_job_file(job_wrapper, **kwargs):
        job_file_kwargs.update(kwargs)
        return job_script.format(work=work)

    runner.get_job_file = fake_get_job_file
    runner.write_executable_script = lambda path, contents, job_io=None: open(path, "w").write(contents)
    runner.get_work_dir_outputs = lambda *a, **k: []

    job = types.SimpleNamespace(id=7, user=types.SimpleNamespace(email="alice@tacc"))
    job_io = types.SimpleNamespace(get_output_fnames=lambda: [], version_path=None)
    jw = types.SimpleNamespace(
        get_id_tag=lambda: "7",
        get_state=lambda: model.Job.states.QUEUED,
        get_job=lambda: job,
        working_directory=str(work),
        tool_working_directory=str(work / "working"),
        prepare=lambda compute_environment=None: None,
        requires_containerization=False,
        outputs_to_working_directory=True,
        shell="/bin/sh",
        job_io=job_io,
        extra_filenames=[],
        job_destination=types.SimpleNamespace(id="tapis", params={"nodeCount": "1", "memoryMB": "8000"}),
        get_destination_configuration=lambda key, default=None: default,
        set_external_id=lambda uuid: None,
        fail=fail or (lambda *a, **k: pytest.fail(f"job failed unexpectedly: {a} {k}")),
    )
    return runner, jw, work, build_command_kwargs, job_file_kwargs


def test_dry_run_writes_manifest_and_request_deriving_fileinputs(monkeypatch, tmp_path):
    runner, jw, work, build_command_kwargs, job_file_kwargs = _dry_run_job(monkeypatch, tmp_path)

    runner.queue_job(jw)

    # The wrapper makes its tmp dir on the execution system, not in Galaxy's
    # local job directory.
    tmp_statement = job_file_kwargs["tmp_dir_creation_statement"]
    assert "/scratch/alice/galaxy/7-0/staged/tmp" in tmp_statement
    assert str(work) not in tmp_statement

    # Nothing was submitted (dry_run).
    assert runner.client.submitted == []

    manifest_path = work / "tapis_manifest.json"
    request_path = work / "tapis_request.json"
    assert manifest_path.exists()
    assert request_path.exists()

    manifest = TapisJobManifest.read(str(manifest_path))
    assert manifest.sealed is True
    # CE-recorded input + sealed wrapper both present.
    roles = {sf.role for sf in manifest.staged_files}
    assert StagedFileRole.INPUT_DATASET in roles
    assert StagedFileRole.WRAPPER in roles
    # Fixed expected outputs sealed in.
    kinds = {o.kind for o in manifest.expected_outputs}
    assert ExpectedOutputKind.EXIT_CODE in kinds
    assert ExpectedOutputKind.TOOL_STDOUT in kinds
    assert ExpectedOutputKind.METADATA_DIR in kinds

    request = json.loads(request_path.read_text())
    assert request["appId"] == "galaxy-zip-launcher"
    assert request["jobType"] == "BATCH"
    assert request["tags"] == ["galaxy-job:7", "galaxy-attempt:0"]
    assert request["memoryMB"] == 8000
    # fileInputs derive from the manifest staged files, including the input.
    sources = {fi["sourceUrl"] for fi in request["fileInputs"]}
    assert "tapis://cwic-galaxy-store/objects/dataset_1.dat" in sources
    manifest_sources = {sf.tapis_source_url for sf in manifest.staged_files}
    assert sources == manifest_sources

    # tool_script.sh is invoked from the staged input root, where
    # _seal_manifest stages it -- not from Galaxy's local job directory.
    assert build_command_kwargs["remote_command_params"] == {"script_directory": manifest.remote.input_root}

    # Control files are sourced from the staging system at their staged path.
    wrapper = next(sf for sf in manifest.staged_files if sf.role == StagedFileRole.WRAPPER)
    assert wrapper.tapis_source_url == f"tapis://cwic-staging{wrapper.remote_path}"


def test_a_job_script_still_pointing_at_the_local_job_dir_is_refused(monkeypatch, tmp_path):
    failures = []
    runner, jw, work, _, _ = _dry_run_job(
        monkeypatch,
        tmp_path,
        job_script="#!/bin/sh\ncd '{work}/elsewhere'\nrun-the-tool\n",
        fail=lambda message, **k: failures.append(message),
    )

    runner.queue_job(jw)

    assert len(failures) == 1
    assert "local paths" in failures[0]
    assert not (work / "tapis_request.json").exists()


def test_remote_tmp_dir_statement_uses_the_remote_path():
    statement = remote_tmp_dir_creation_statement(None, "/scratch/alice/7-0/staged/tmp")

    assert "mkdir -p '/scratch/alice/7-0/staged/tmp'" in statement
    assert statement.endswith("echo '/scratch/alice/7-0/staged/tmp')")
    assert remote_tmp_dir_creation_statement("true", "/r/tmp") == remote_tmp_dir_creation_statement(None, "/r/tmp")


def test_remote_tmp_dir_statement_keeps_an_explicit_expression():
    # A destination's tmp_dir can be a shell expression such as $TMPDIR; it
    # names a location on the execution host already, so it passes through.
    assert remote_tmp_dir_creation_statement("$TMPDIR", "/r/tmp") == "$TMPDIR"


def test_wrapper_app_arg_name_matches_the_registered_app_definition():
    """Regression: Tapis matches a request appArg to the app definition BY NAME.

    A mismatch does not error -- Tapis appends the app's own REQUIRED arg carrying
    its literal placeholder, and the launcher execs the wrong path.
    """
    app_def = os.path.join(os.path.dirname(runner_module.__file__), "util", "tapis", "app-definition.json")
    with open(app_def) as fh:
        definition = json.load(fh)
    declared = [a["name"] for a in definition["jobAttributes"]["parameterSet"]["appArgs"]]
    assert WRAPPER_APP_ARG_NAME in declared

    # And the app must NOT carry an archiveFilter: app-level entries merge with
    # the request's and can never be cleared by a job.
    assert "archiveFilter" not in definition["jobAttributes"]["parameterSet"]


def test_queue_job_requires_outputs_to_working_directory(monkeypatch):
    """Staged execution cannot write straight into Galaxy's object store.

    Galaxy's own docs for outputs_to_working_directory name exactly this case
    ("the jobs are run by a different user than the galaxy user"). Without it a
    declared output's false_path IS its real object-store path.
    """

    _install_fake_surface(monkeypatch, supported=True)
    failures = []
    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    jw = types.SimpleNamespace(
        get_id_tag=lambda: "9",
        get_state=lambda: model.Job.states.QUEUED,
        outputs_to_working_directory=False,
        fail=lambda message, **kw: failures.append(message),
    )

    runner.queue_job(jw)

    assert len(failures) == 1
    assert "outputs_to_working_directory" in failures[0]


def test_unsupported_tool_failure_points_at_job_conf_routing(monkeypatch):
    """A tool outside the surface is a ROUTING problem, not a broken tool.

    __DATA_FETCH__ backs every upload and the RAS DRS import path, so an admin
    who sees this needs to be told to route it to a local destination -- not sent
    hunting for a tool bug.
    """

    _install_fake_surface(monkeypatch, supported=False, reasons=["upload/data-fetch tools ..."])
    failures = []
    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    jw = types.SimpleNamespace(
        get_id_tag=lambda: "9",
        get_state=lambda: model.Job.states.QUEUED,
        outputs_to_working_directory=True,
        fail=lambda message, **kw: failures.append(message),
    )

    runner.queue_job(jw)

    assert len(failures) == 1
    assert "job_conf" in failures[0] and "local destination" in failures[0]


def test_job_type_defaults_to_batch_and_is_overridable():
    """BATCH goes to the exec system's scheduler (LS6/Slurm, via Tapis SSHing to
    the login node as the user); FORK runs directly on a host with no queue --
    the right shape for a VM, and how the TDD's ingestion VM works."""
    manifest = _manifest()
    kw: dict[str, Any] = dict(
        app_id="a",
        app_version="1",
        wrapper_remote_path="/w",
        job_name="n",
        tags=[],
        log_config={},
    )
    assert render_tapis_request(manifest, [], **kw)["jobType"] == "BATCH"
    assert render_tapis_request(manifest, [], job_type="FORK", **kw)["jobType"] == "FORK"


# ---------------------------------------------------------------------------
# Command-line path remoting
# ---------------------------------------------------------------------------


def test_local_tool_script_path_is_caught_rather_than_rewritten():
    """tool_script.sh reaches the command line already remote, via the
    script_directory queue_job passes to build_command. If a Galaxy-local path to
    it ever comes back, the drift guard must catch it -- every tool would
    otherwise exec a file that does not exist on the compute node."""
    layout = _layout()
    local = "/galaxy/jobs/000/7"
    cmd = f"/bin/sh {local}/tool_script.sh"

    out = rewrite_command_paths(cmd, local, layout)

    assert find_unmapped_local_paths(out, local) == [f"{local}/tool_script.sh"]


def test_control_paths_go_to_staged_and_produced_paths_go_to_job():
    layout = _layout()
    local = "/galaxy/jobs/000/7"
    cmd = (
        f"cat {local}/configs/tool_x.cfg > {local}/working/out.txt; "
        f"cp {local}/outputs/dataset_1.dat {local}/metadata/m.json"
    )

    out = rewrite_command_paths(cmd, local, layout)

    # Staged in -> never archived.
    assert f"{layout.configs_dir}/tool_x.cfg" in out
    # Produced -> inside the archived tree.
    assert f"{layout.working_dir}/out.txt" in out
    assert f"{layout.outputs_dir}/dataset_1.dat" in out
    assert f"{layout.metadata_dir}/m.json" in out
    assert find_unmapped_local_paths(out, local) == []


def test_unmapped_local_path_is_detected():
    """The drift guard: a local job-dir path we have no mapping for means
    something injected a file we never staged. queue_job fails on this rather
    than submitting a command line that points at nothing."""
    layout = _layout()
    local = "/galaxy/jobs/000/7"
    cmd = f"python {local}/mystery_helper.py --in {local}/working/a.txt"

    out = rewrite_command_paths(cmd, local, layout)
    leftovers = find_unmapped_local_paths(out, local)

    assert leftovers == [f"{local}/mystery_helper.py"]


def test_rewrite_is_idempotent_and_leaves_unrelated_paths_alone():
    layout = _layout()
    local = "/galaxy/jobs/000/7"
    cmd = f"/usr/bin/tool --ref /cvmfs/data/hg38.fa --script {local}/tool_script.sh"

    once = rewrite_command_paths(cmd, local, layout)
    twice = rewrite_command_paths(once, local, layout)

    assert once == twice
    assert "/cvmfs/data/hg38.fa" in once


# ---------------------------------------------------------------------------
# duplicate-submit guard
#
# Galaxy does not call recover() when a job has a runner name but no external
# id -- jobs/handler.py:335 clears the runner name and requeues as NEW -- so the
# crash window between the POST and set_external_id() comes back through
# queue_job. Both paths must refuse to resubmit unless Tapis confirms there is
# no prior job.
# ---------------------------------------------------------------------------


def _marker_manifest(path, *, marker="1-0-abc", uuid_value=None):

    manifest = TapisJobManifest(
        galaxy_job_id=1,
        attempt=0,
        tapis_tenant="cwic",
        tapis_username="alice",
        exec_system_id="cwic-exec",
        staging_system_id="cwic-staging",
        dataset_store_system_id="cwic-store",
        archive_system_id="cwic-store",
        archive_system_dir="archives/1-0",
        remote=_layout(),
    )
    manifest.submit_marker = marker
    manifest.tapis_job_uuid = uuid_value
    manifest.write(str(path))
    return manifest


def test_prior_submit_marker_detects_only_the_crash_window(tmp_path):

    detect = TapisJobRunner._prior_submit_marker

    missing = tmp_path / "absent.json"
    assert detect(str(missing)) is False

    # marker written, uuid not yet committed -> may or may not have been submitted
    crashed = tmp_path / "crashed.json"
    _marker_manifest(crashed)
    assert detect(str(crashed)) is True

    # uuid present -> submission completed, external id is authoritative
    done = tmp_path / "done.json"
    _marker_manifest(done, uuid_value="tapis-uuid-1")
    assert detect(str(done)) is False


def test_reconcile_by_tag_raises_rather_than_reporting_no_match(monkeypatch):

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    runner.service_token_source = _FakeServiceSource()
    runner._token_source_kind = "static"

    def boom(tag, *, token):
        raise RuntimeError("search endpoint down")

    runner.client = types.SimpleNamespace(search_jobs_by_tag=boom)
    runner._service_token_obj = lambda: types.SimpleNamespace(access_token="svc")

    with pytest.raises(ReconcileUnavailable):
        runner._reconcile_by_tag(types.SimpleNamespace(id=1))


def test_reconcile_by_tag_returns_none_when_search_confirms_no_match():

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    runner.client = types.SimpleNamespace(search_jobs_by_tag=lambda tag, *, token: [])
    runner._service_token_obj = lambda: types.SimpleNamespace(access_token="svc")

    assert runner._reconcile_by_tag(types.SimpleNamespace(id=1)) is None


def test_recover_fails_closed_when_prior_submission_cannot_be_confirmed(tmp_path):
    # A marker exists and Tapis is unreachable: requeueing could double-charge
    # the allocation and orphan a job already running as the user.

    work = tmp_path / "job_work"
    work.mkdir()
    _marker_manifest(work / MANIFEST_FILENAME)

    runner: Any = TapisJobRunner.__new__(TapisJobRunner)
    requeued = []
    failures = []
    runner.put = lambda jw: requeued.append(jw)

    def unavailable(job):
        raise ReconcileUnavailable("search endpoint down")

    runner._reconcile_by_tag = unavailable

    job = types.SimpleNamespace(id=1, get_job_runner_external_id=lambda: None, state="new")
    job_wrapper = types.SimpleNamespace(
        working_directory=str(work),
        get_id_tag=lambda: "1",
        fail=lambda msg: failures.append(msg),
    )

    runner.recover(job, job_wrapper)

    assert requeued == [], "must not resubmit on an unconfirmed search"
    assert len(failures) == 1
    assert "not resubmitted" in failures[0]
