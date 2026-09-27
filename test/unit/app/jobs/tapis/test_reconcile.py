"""Tag-based reconciliation logic (pure, no Galaxy import)."""

import pytest

from galaxy.jobs.runners.util.tapis import reconcile
from galaxy.jobs.runners.util.tapis.manifest import (
    RemoteLayout,
    TapisJobManifest,
)
from galaxy.jobs.runners.util.tapis.tokens import ServiceTapisToken


def _manifest(*, job_id=42, attempt=1, submit_marker="m-1", uuid=None):
    layout = RemoteLayout(
        job_dir="/scratch/u/42-1",
        working_dir="/scratch/u/42-1/working",
        configs_dir="/scratch/u/42-1/configs",
        tools_dir="/scratch/u/42-1/tools",
        outputs_dir="/scratch/u/42-1/outputs",
        metadata_dir="/scratch/u/42-1/metadata",
        tmp_dir="/scratch/u/42-1/tmp",
    )
    return TapisJobManifest(
        galaxy_job_id=job_id,
        attempt=attempt,
        tapis_tenant="cfde",
        tapis_username="alice",
        exec_system_id="cwic-dev-exec-ls6",
        staging_system_id="cwic-dev-staging",
        dataset_store_system_id="cwic-dev-galaxy-store",
        archive_system_id="cwic-dev-galaxy-store",
        archive_system_dir="/archive/42-1",
        remote=layout,
        submit_marker=submit_marker,
        tapis_job_uuid=uuid,
    )


class FakeClient:
    """Records the search args and returns a canned list of job records."""

    def __init__(self, records):
        self._records = records
        self.calls = []

    def search_jobs_by_tag(self, tag, *, token):
        self.calls.append((tag, token))
        return list(self._records)


def _rec(uuid, job_id=42, attempt=1, extra_tags=None):
    tags = [reconcile.job_tag(job_id), reconcile.attempt_tag(attempt)]
    if extra_tags:
        tags.extend(extra_tags)
    return {"uuid": uuid, "status": "RUNNING", "tags": tags}


def test_zero_matches_returns_none_and_searches_by_job_tag():
    client = FakeClient([])
    result = reconcile.reconcile_job(client, _manifest(), "svc-token")
    assert result is None
    assert client.calls == [("galaxy-job:42", "svc-token")]


def test_one_match_returns_uuid():
    client = FakeClient([_rec("JOB-AAA")])
    assert reconcile.reconcile_job(client, _manifest(), "svc-token") == "JOB-AAA"


def test_two_distinct_matches_raise_with_uuids():
    client = FakeClient([_rec("JOB-AAA"), _rec("JOB-BBB")])
    with pytest.raises(reconcile.ReconcileError) as excinfo:
        reconcile.reconcile_job(client, _manifest(), "svc-token")
    assert sorted(excinfo.value.matches) == ["JOB-AAA", "JOB-BBB"]


def test_duplicate_records_same_uuid_dedupe_to_single():
    client = FakeClient([_rec("JOB-AAA"), _rec("JOB-AAA")])
    assert reconcile.reconcile_job(client, _manifest(), "svc-token") == "JOB-AAA"


def test_other_attempt_is_ignored():
    # A record tagged for the same galaxy job but a different attempt must not
    # be adopted -- that would monitor the wrong run.
    client = FakeClient([_rec("JOB-OLD", attempt=1), _rec("JOB-NEW", attempt=2)])
    assert reconcile.reconcile_job(client, _manifest(attempt=2), "svc-token") == "JOB-NEW"


def test_record_missing_attempt_tag_is_ignored():
    stray = {"uuid": "JOB-STRAY", "tags": [reconcile.job_tag(42)]}  # no attempt tag
    client = FakeClient([stray])
    assert reconcile.reconcile_job(client, _manifest(), "svc-token") is None


def test_already_adopted_returns_uuid_without_search():
    client = FakeClient([_rec("SHOULD-NOT-BE-USED")])
    result = reconcile.reconcile_job(client, _manifest(uuid="JOB-ALREADY"), "svc-token")
    assert result == "JOB-ALREADY"
    assert client.calls == []  # no search when already adopted


def test_no_submit_marker_returns_none_without_search():
    client = FakeClient([_rec("JOB-AAA")])
    result = reconcile.reconcile_job(client, _manifest(submit_marker=None), "svc-token")
    assert result is None
    assert client.calls == []  # nothing was POSTed, so nothing to reconcile


def test_service_token_object_is_unwrapped_to_access_token():
    client = FakeClient([])
    token = ServiceTapisToken(access_token="bearer-xyz")
    reconcile.reconcile_job(client, _manifest(), token)
    assert client.calls == [("galaxy-job:42", "bearer-xyz")]


def test_submit_tags_helper_matches_search_tag():
    tags = reconcile.submit_tags(42, 3)
    assert tags == ["galaxy-job:42", "galaxy-attempt:3"]
    assert reconcile.job_tag(42) in tags
