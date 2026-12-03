import json
import threading
from typing import (
    Any,
    cast,
)

import pytest

from galaxy.jobs.runners.util.tapis.client import TapisTransientError
from galaxy.jobs.runners.util.tapis.request_params import WRAPPER_APP_ARG_NAME
from galaxy.jobs.runners.util.tapis.scratch import ScratchRootResolver
from galaxy.jobs.runners.util.tapis.tokens import (
    TapisTokenError,
    UserTapisToken,
)

SUBDIR = "galaxy/pulsar"
PROBE_SUFFIX = f"/{SUBDIR}/_scratch_probe"


def _token(username="alice"):
    return UserTapisToken(access_token="tok-secret", tapis_username=username)


class FakeClient:
    def __init__(self, scratch="/scratch/07/alice", error=None, gate: threading.Event | None = None):
        self.scratch = scratch
        self.error = error
        self.gate = gate
        self.requests: list[dict[str, Any]] = []
        self.entered = threading.Event()

    def submit_job(self, request, *, token):
        self.requests.append(request)
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.error:
            raise self.error
        return {"execSystemExecDir": f"{self.scratch}{PROBE_SUFFIX}", "uuid": "probe-1"}


def _resolver(client, tmp_path, tenant="cfde", system="galaxy-ls6"):
    return ScratchRootResolver(
        client,
        tenant=tenant,
        exec_system_id=system,
        app_id="app",
        app_version="0.1",
        cache_path=str(tmp_path / "cache.json"),
        jobs_subdir=SUBDIR,
    )


def test_resolve_caches(tmp_path):
    client = FakeClient()
    resolver = _resolver(client, tmp_path)

    assert resolver.resolve("alice", _token()) == "/scratch/07/alice"
    assert resolver.resolve("alice", _token()) == "/scratch/07/alice"
    # A fresh resolver reads the persisted cache.
    assert _resolver(client, tmp_path).resolve("alice", _token()) == "/scratch/07/alice"

    assert len(client.requests) == 1
    request = client.requests[0]
    assert request["appId"] == "app"
    assert request["appVersion"] == "0.1"
    assert request["execSystemId"] == "galaxy-ls6"
    # An instant /bin/true on the login node, not a Slurm job.
    assert request["jobType"] == "FORK"
    probe_dir = f"HOST_EVAL($SCRATCH){PROBE_SUFFIX}"
    assert request["execSystemExecDir"] == probe_dir
    assert request["execSystemOutputDir"] == probe_dir
    assert request["parameterSet"]["appArgs"] == [{"name": WRAPPER_APP_ARG_NAME, "arg": "/bin/true"}]
    assert "tok-secret" not in (tmp_path / "cache.json").read_text()
    assert json.loads((tmp_path / "cache.json").read_text())


def test_resolve_rejects_other_users_path(tmp_path):
    client = FakeClient(scratch="/scratch/07/mallory")
    with pytest.raises(TapisTokenError) as excinfo:
        _resolver(client, tmp_path).resolve("alice", _token())
    assert excinfo.value.code == TapisTokenError.SCRATCH_UNRESOLVED
    assert not (tmp_path / "cache.json").exists()


@pytest.mark.parametrize("path", ["HOST_EVAL($SCRATCH)/galaxy/pulsar/_scratch_probe", "/scratch/07/alice/elsewhere"])
def test_resolve_rejects_unresolved_or_unexpected_response(tmp_path, path):
    class Odd(FakeClient):
        def submit_job(self, request, *, token):
            return {"execSystemExecDir": path}

    with pytest.raises(TapisTokenError) as excinfo:
        _resolver(Odd(), tmp_path).resolve("alice", _token())
    assert excinfo.value.code == TapisTokenError.SCRATCH_UNRESOLVED


def test_transient_error_propagates_and_is_not_cached(tmp_path):
    client = FakeClient(error=TapisTransientError(503, "boom"))
    resolver = _resolver(client, tmp_path)
    with pytest.raises(TapisTransientError):
        resolver.resolve("alice", _token())
    client.error = None
    assert resolver.resolve("alice", _token()) == "/scratch/07/alice"


def test_other_submit_failure_is_scratch_unresolved_without_token(tmp_path):
    client = FakeClient(error=RuntimeError("bad tok-secret"))
    with pytest.raises(TapisTokenError) as excinfo:
        _resolver(client, tmp_path).resolve("alice", _token())
    assert excinfo.value.code == TapisTokenError.SCRATCH_UNRESOLVED
    assert "tok-secret" not in str(excinfo.value)


def test_cache_key_includes_tenant_and_system(tmp_path):
    client = FakeClient()
    _resolver(client, tmp_path, tenant="cfde", system="a").resolve("alice", _token())
    _resolver(client, tmp_path, tenant="other", system="a").resolve("alice", _token())
    _resolver(client, tmp_path, tenant="cfde", system="b").resolve("alice", _token())
    assert len(client.requests) == 3


def test_concurrent_misses_submit_once(tmp_path):
    gate = threading.Event()
    client = FakeClient(gate=gate)
    resolver = _resolver(client, tmp_path)
    results: list[str] = []

    def work():
        results.append(resolver.resolve("alice", _token()))

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    assert client.entered.wait(10)
    gate.set()
    for thread in threads:
        thread.join(10)

    assert results == ["/scratch/07/alice"] * 4
    assert len(client.requests) == 1


@pytest.mark.parametrize("bad", ["/scratch/07/mallory", "/etc", 5, None, "/scratch/٠١/alice"])
def test_bad_cached_entry_is_reprobed_and_overwritten(tmp_path, bad):
    client = FakeClient()
    resolver = _resolver(client, tmp_path)
    key = resolver._key("alice")
    (tmp_path / "cache.json").write_text(json.dumps({key: bad}))

    assert resolver.resolve("alice", _token()) == "/scratch/07/alice"
    assert len(client.requests) == 1
    assert json.loads((tmp_path / "cache.json").read_text())[key] == "/scratch/07/alice"


def test_jobs_subdir_is_normalized_for_the_probe(tmp_path):
    client = FakeClient()
    resolver = ScratchRootResolver(
        cast(Any, client),
        tenant="cfde",
        exec_system_id="s",
        app_id="app",
        app_version="0.1",
        cache_path=str(tmp_path / "cache.json"),
        jobs_subdir="/galaxy/pulsar/",
    )
    resolver.resolve("alice", _token())
    assert client.requests[0]["execSystemExecDir"] == f"HOST_EVAL($SCRATCH){PROBE_SUFFIX}"
