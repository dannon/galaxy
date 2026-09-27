"""Offline validation of rendered Tapis requests against the real Tapis schema.

This is the cheapest bug-catcher we have: no tenant, no account, no network. It
checks the request we would actually POST against Tapis' own published
ReqSubmitJob schema, catching misspelled fields, wrong types and missing required
fields at unit-test speed.

The negative tests matter as much as the positive one -- they prove the validator
is actually looking, rather than passing everything.
"""

import pytest

from galaxy.jobs.runners.tapis import render_tapis_request
from galaxy.jobs.runners.util.tapis.validate import (
    assert_valid,
    schema_version,
    validate_submit_request,
)
from .test_runner import _manifest


def _minimal():
    return {"name": "galaxy-1-0", "appId": "galaxy-tapis-launcher", "appVersion": "1.0"}


def test_vendored_schema_records_its_provenance():
    # If this is "unknown" the vendored file lost its provenance header and we
    # can no longer tell which Tapis version we validate against.
    assert schema_version() != "unknown"


def test_minimal_request_is_valid():
    assert validate_submit_request(_minimal()) == []


def test_missing_required_field_is_caught():
    body = _minimal()
    del body["appId"]
    problems = validate_submit_request(body)
    assert any("appId" in p for p in problems)


def test_wrong_type_is_caught():
    body = _minimal()
    body["nodeCount"] = "not-a-number"
    assert any("nodeCount" in p for p in validate_submit_request(body))


def test_misspelled_field_is_caught_in_strict_mode():
    """The published schema does NOT set additionalProperties:false, so this is
    exactly the failure strict mode exists for: Tapis ignores a field it does not
    recognize, and the job silently runs with the wrong layout."""
    body = _minimal()
    body["execSystemInputDirr"] = "/scratch/u/1-0/staged"  # typo
    assert validate_submit_request(body, strict=True) != []
    # ...and the letter of the spec would let it through, which is why we default
    # to strict.
    assert validate_submit_request(body, strict=False) == []


def test_bad_nested_file_input_is_caught():
    body = _minimal()
    body["fileInputs"] = [
        {"sourceUrl": "tapis://s/a.dat", "targetPath": "inputs/a.dat", "inputMode": "REQUIRED"}
    ]  # request-level inputs have no inputMode
    assert any("fileInputs" in p for p in validate_submit_request(body, strict=True))


def test_assert_valid_raises_with_every_problem():
    body = _minimal()
    del body["name"]
    body["nodeCount"] = "x"
    with pytest.raises(ValueError, match="does not match the Tapis v3 schema"):
        assert_valid(body, context="unit test")


def test_the_request_we_actually_render_is_schema_valid():
    """The real thing: render a request the way queue_job does and validate it."""
    request = render_tapis_request(
        _manifest(),
        [{"sourceUrl": "tapis://store/d.dat", "targetPath": "inputs/d.dat"}],
        app_id="galaxy-tapis-launcher",
        app_version="1.0",
        wrapper_remote_path="/scratch/u/7-0/staged/galaxy_7.sh",
        job_name="galaxy-7-0",
        tags=["galaxy-job:7", "galaxy-attempt:0"],
        log_config={"stdoutFilename": "galaxy_7.o", "stderrFilename": "galaxy_7.e"},
        scheduler_options=[{"name": "opt0", "arg": "--partition=normal"}],
        resources={"nodeCount": 1, "coresPerNode": 8, "memoryMB": 16000, "maxMinutes": 120},
    )
    assert_valid(request, context="render_tapis_request")


@pytest.mark.parametrize("job_type", ["BATCH", "FORK"])
def test_both_job_types_render_schema_valid_requests(job_type):
    request = render_tapis_request(
        _manifest(),
        [],
        app_id="a",
        app_version="1",
        wrapper_remote_path="/w",
        job_name="n",
        tags=[],
        log_config={},
        job_type=job_type,
    )
    assert_valid(request, context=f"jobType={job_type}")
