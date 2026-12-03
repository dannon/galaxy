"""Unit tests for galaxy.jobs.runners.util.tapis.client.TapisClient.

Pure-logic: a FakeSession records every request and returns canned Tapis
envelopes, so nothing here touches Galaxy or the network. Covers header
injection, envelope unwrapping, error raising, and the exact paths/bodies for
the job, files and permission surface the runner depends on.
"""

import json
import logging
import os
import traceback
from typing import Any

import pytest
import requests

from galaxy.jobs.runners.util.tapis.client import (
    TapisApiError,
    TapisClient,
    TapisTransientError,
)

BASE = "https://cfde.tapis.io"
TENANT = "cfde"
TOKEN = "user-token-abc"


class FakeResponse:
    def __init__(self, status_code=200, json_body=None, content=b"", text=None, chunks=None):
        self.status_code = status_code
        self._chunks = chunks
        self._json = json_body
        self.content = content
        if text is not None:
            self.text = text
        elif json_body is not None:
            self.text = json.dumps(json_body)
        else:
            self.text = ""

    def iter_content(self, chunk_size=None):
        for chunk in self._chunks or []:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        pass

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


def envelope(result, status="success", message="ok"):
    return FakeResponse(200, {"status": status, "message": message, "version": "1.x", "result": result})


class FakeSession:
    """Records calls; returns responses from a handler or a fixed default."""

    def __init__(self, handler=None, default=None):
        self.calls = []
        self._handler = handler
        self._default = default if default is not None else envelope({})

    def _record(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self._handler is not None:
            return self._handler(method, url, kwargs)
        return self._default

    def get(self, url, **kwargs):
        return self._record("get", url, **kwargs)

    def post(self, url, **kwargs):
        return self._record("post", url, **kwargs)

    def put(self, url, **kwargs):
        return self._record("put", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._record("delete", url, **kwargs)

    @property
    def last(self):
        return self.calls[-1]


def make_client(handler=None, default=None, **kw):
    session = FakeSession(handler=handler, default=default)
    return TapisClient(BASE, TENANT, session=session, **kw), session


# -- submit / status / result-unwrapping / header injection -------------


def test_submit_job_posts_request_and_unwraps_result():
    record = {"uuid": "JOB-1", "status": "PENDING"}
    client, session = make_client(default=envelope(record))
    request = {"appId": "galaxy-launcher", "appVersion": "1.0", "name": "job-5-0"}

    result = client.submit_job(request, token=TOKEN)

    assert result == record
    call = session.last
    assert call["method"] == "post"
    assert call["url"] == f"{BASE}/v3/jobs/submit"
    assert call["json"] == request
    assert call["headers"]["X-Tapis-Token"] == TOKEN


def test_get_system_asks_for_the_unresolved_effective_user():
    # By default Tapis resolves ${apiUserId} to the caller, which would make a
    # per-user system and a static one look identical to the check that uses this.
    client, session = make_client(default=envelope({"id": "exec", "effectiveUserId": "${apiUserId}"}))

    system = client.get_system("exec", token=TOKEN)

    assert system["effectiveUserId"] == "${apiUserId}"
    assert session.last["method"] == "get"
    assert session.last["url"] == f"{BASE}/v3/systems/exec"
    assert session.last["params"]["resolveEffectiveUser"] == "false"


def test_get_status_returns_status_and_condition():
    client, session = make_client(default=envelope({"status": "FAILED", "condition": "JOB_REMOTE_OUTCOME_ERROR"}))

    status = client.get_status("JOB-1", token=TOKEN)

    assert status == {"status": "FAILED", "condition": "JOB_REMOTE_OUTCOME_ERROR"}
    assert session.last["url"] == f"{BASE}/v3/jobs/JOB-1/status"
    assert session.last["method"] == "get"


def test_get_history_returns_list():
    events = [{"event": "JOB_NEW_STATUS"}, {"event": "JOB_RUNNING"}]
    client, session = make_client(default=envelope(events))

    assert client.get_history("JOB-1", token=TOKEN) == events
    assert session.last["url"] == f"{BASE}/v3/jobs/JOB-1/history"


def test_cancel_job_posts_body_and_returns_none():
    client, session = make_client(default=envelope({"message": "cancelled"}))

    assert client.cancel_job("JOB-1", token=TOKEN) is None
    assert session.last["method"] == "post"
    assert session.last["url"] == f"{BASE}/v3/jobs/JOB-1/cancel"
    assert session.last["json"] == {}


# -- job history sharing -------------------------------------------------


def test_share_job_history_body_shape_and_path():
    client, session = make_client()

    client.share_job_history("JOB-1", "galaxy-svc", token=TOKEN)

    call = session.last
    assert call["method"] == "post"
    assert call["url"] == f"{BASE}/v3/jobs/JOB-1/share"
    assert call["json"] == {
        "grantee": "galaxy-svc",
        "jobResource": ["JOB_HISTORY"],
        "jobPermission": "READ",
    }
    assert call["headers"]["X-Tapis-Token"] == TOKEN


def test_search_jobs_by_tag():
    hits = [{"uuid": "JOB-1"}]
    client, session = make_client(default=envelope(hits))

    assert client.search_jobs_by_tag("galaxy-job:5", token=TOKEN) == hits
    call = session.last
    # The form cfde accepts; it rejects the POST condition-list form.
    assert call["method"] == "get"
    assert call["url"] == f"{BASE}/v3/jobs/search"
    assert call["params"] == {
        "tags.in": "galaxy-job:5",
        "listType": "MY_JOBS",
        "select": "uuid,name,status,tags,created",
    }
    assert "json" not in call
    assert call["headers"]["X-Tapis-Token"] == TOKEN


def test_search_jobs_by_tag_url_encodes_the_tag():
    prepared = requests.Request(
        "GET", f"{BASE}/v3/jobs/search", params={"tags.in": "galaxy-job:5", "listType": "MY_JOBS"}
    ).prepare()
    assert prepared.url == f"{BASE}/v3/jobs/search?tags.in=galaxy-job%3A5&listType=MY_JOBS"


def test_search_jobs_by_tag_propagates_error_rather_than_faking_no_match():
    # A failed search must NOT look like "no prior job exists". Callers treat an
    # empty list as permission to submit, so swallowing the error here would
    # cause the duplicate submission the search exists to prevent.
    import pytest

    from galaxy.jobs.runners.util.tapis.client import TapisApiError

    def handler(method, url, kwargs):
        raise TapisApiError(400, "bad search operator")

    client, _ = make_client(handler=handler)
    with pytest.raises(TapisApiError):
        client.search_jobs_by_tag("galaxy-job:5", token=TOKEN)


# -- files ops -----------------------------------------------------------


def test_files_mkdir_names_dir_in_body_not_url():
    client, session = make_client()

    client.files_mkdir("cwic-store", "jobs/5-0/inputs", token=TOKEN)

    call = session.last
    assert call["method"] == "post"
    assert call["url"] == f"{BASE}/v3/files/ops/cwic-store"
    assert call["json"] == {"path": "jobs/5-0/inputs"}


def test_files_upload_multipart_and_path():
    client, session = make_client()

    client.files_upload("cwic-store", "jobs/5-0/configs/wrapper.sh", b"#!/bin/sh\n", token=TOKEN)

    call = session.last
    assert call["method"] == "post"
    assert call["url"] == f"{BASE}/v3/files/ops/cwic-store/jobs/5-0/configs/wrapper.sh"
    name, content = call["files"]["file"]
    assert name == "wrapper.sh"
    assert content == b"#!/bin/sh\n"
    assert call["headers"]["X-Tapis-Token"] == TOKEN


def test_files_list_returns_list():
    listing = [{"name": "a.txt", "type": "file"}]
    client, session = make_client(default=envelope(listing))

    assert client.files_list("cwic-store", "jobs/5-0", token=TOKEN) == listing
    assert session.last["url"] == f"{BASE}/v3/files/ops/cwic-store/jobs/5-0"


def test_files_download_returns_raw_bytes():
    client, session = make_client(default=FakeResponse(200, content=b"\x00binary"))

    data = client.files_download("cwic-store", "archive/5-0/outputs/out.dat", token=TOKEN)

    assert data == b"\x00binary"
    assert session.last["url"] == f"{BASE}/v3/files/content/cwic-store/archive/5-0/outputs/out.dat"


# -- files permissions ---------------------------------------------------


def test_get_file_permission_returns_permission():
    client, session = make_client(default=envelope({"permission": "READ", "username": "userb"}))

    assert client.get_file_permission("cwic-store", "datasets/000/dataset_1.dat", "userb", token=TOKEN) == "READ"
    call = session.last
    assert call["method"] == "get"
    assert call["url"] == f"{BASE}/v3/files/permissions/cwic-store/datasets/000/dataset_1.dat"
    assert call["params"] == {"username": "userb"}


def test_get_file_permission_none_when_absent_or_unknown():
    client, _ = make_client(default=envelope({"permission": None}))
    assert client.get_file_permission("s", "p", "u", token=TOKEN) is None

    client2, _ = make_client(default=envelope(None))
    assert client2.get_file_permission("s", "p", "u", token=TOKEN) is None


def test_grant_file_permission_body():
    client, session = make_client()

    client.grant_file_permission("cwic-store", "datasets/000/dataset_1.dat", "userb", "READ", token=TOKEN)

    call = session.last
    assert call["method"] == "post"
    assert call["url"] == f"{BASE}/v3/files/permissions/cwic-store/datasets/000/dataset_1.dat"
    assert call["json"] == {"username": "userb", "permission": "READ"}


def test_grant_file_permission_accepts_enum_like():
    class Perm:
        value = "MODIFY"

    client, session = make_client()
    client.grant_file_permission("s", "p", "u", Perm(), token=TOKEN)
    assert session.last["json"] == {"username": "u", "permission": "MODIFY"}


def test_revoke_file_permission_delete_with_username_query():
    client, session = make_client()

    client.revoke_file_permission("cwic-store", "datasets/000/dataset_1.dat", "userb", token=TOKEN)

    call = session.last
    assert call["method"] == "delete"
    assert call["url"] == f"{BASE}/v3/files/permissions/cwic-store/datasets/000/dataset_1.dat"
    assert call["params"] == {"username": "userb"}


# -- oauth2 client credentials ------------------------------------------


def test_client_credentials_token_basic_auth_and_expiry():
    result = {"access_token": {"access_token": "svc-jwt", "expires_at": "2030-01-01T00:00:00+00:00"}}
    client, session = make_client(default=envelope(result))

    token, expires_at = client.client_credentials_token("clientid", "secret")

    assert token == "svc-jwt"
    assert expires_at is not None and expires_at.year == 2030
    call = session.last
    assert call["url"] == f"{BASE}/v3/oauth2/tokens"
    assert call["data"] == {"grant_type": "client_credentials"}
    import base64

    assert call["headers"]["Authorization"] == "Basic " + base64.b64encode(b"clientid:secret").decode()
    # No user token header on the credential exchange.
    assert "X-Tapis-Token" not in call["headers"]


def test_client_credentials_token_expires_in_fallback():
    result = {"access_token": {"access_token": "svc-jwt", "expires_in": 14400}}
    client, _ = make_client(default=envelope(result))

    token, expires_at = client.client_credentials_token("c", "s")
    assert token == "svc-jwt"
    assert expires_at is not None  # computed from now + expires_in


# -- error handling ------------------------------------------------------


def test_non_2xx_raises_with_envelope_message_and_body():
    body = {"status": "error", "message": "user not authorized", "result": None}
    client, _ = make_client(default=FakeResponse(403, json_body=body))

    with pytest.raises(TapisApiError) as exc:
        client.get_status("JOB-1", token=TOKEN)

    assert exc.value.status == 403
    assert exc.value.message == "user not authorized"
    assert exc.value.body == body


def test_non_2xx_non_json_body_falls_back_to_text():
    client, _ = make_client(default=FakeResponse(502, text="bad gateway"))

    with pytest.raises(TapisApiError) as exc:
        client.submit_job({}, token=TOKEN)

    assert exc.value.status == 502
    assert exc.value.message == "bad gateway"
    assert exc.value.body is None


# -- transport params ----------------------------------------------------


def test_verify_ssl_and_timeout_passed_through():
    client, session = make_client(timeout=12.5, verify_ssl=False)
    client.get_status("JOB-1", token=TOKEN)
    assert session.last["timeout"] == 12.5
    assert session.last["verify"] is False


def test_defaults_verify_true_timeout_60():
    client, session = make_client()
    client.get_status("JOB-1", token=TOKEN)
    assert session.last["verify"] is True
    assert session.last["timeout"] == 60.0


def test_files_list_pages_until_short_page():
    """Regression: Tapis Files listing defaults to 1000 entries per page.

    Without paging, a large archived directory silently truncates and output
    reconstruction returns a partial set with no error.
    """
    pages = [
        [{"name": f"f{i}", "type": "file"} for i in range(3)],  # full page
        [{"name": "f3", "type": "file"}],  # short -> stop
    ]
    seen = []

    def handler(method, url, kwargs):
        seen.append(dict(kwargs.get("params") or {}))
        return envelope(pages[len(seen) - 1])

    client, _ = make_client(handler=handler)
    out = client.files_list("sys", "arch/dir", token=TOKEN, page_size=3)

    assert [e["name"] for e in out] == ["f0", "f1", "f2", "f3"]
    assert seen == [{"limit": 3, "offset": 0}, {"limit": 3, "offset": 3}]


def test_files_list_refuses_to_return_a_silently_partial_listing():
    from galaxy.jobs.runners.util.tapis.client import TapisApiError

    def handler(method, url, kwargs):
        # Always a full page -> would page forever; the guard must trip.
        return envelope([{"name": "f", "type": "file"}] * 4)

    client, _ = make_client(handler=handler)
    with pytest.raises(TapisApiError, match="partial directory listing"):
        client.files_list("sys", "d", token=TOKEN, page_size=4, max_entries=8)


# -- streaming files + transient classification ---------------------------


def test_files_delete_ok_and_404():
    client, session = make_client(default=FakeResponse(200, {"status": "success"}))
    assert client.files_delete("cwic-store", "jobs/5-0/old.dat", token=TOKEN) is None
    assert session.last["method"] == "delete"
    assert session.last["url"] == f"{BASE}/v3/files/ops/cwic-store/jobs/5-0/old.dat"
    assert session.last["headers"]["X-Tapis-Token"] == TOKEN

    client, _ = make_client(default=FakeResponse(404, {"message": "not found"}))
    assert client.files_delete("cwic-store", "gone", token=TOKEN) is None

    client, _ = make_client(default=FakeResponse(403, {"message": "nope"}))
    with pytest.raises(TapisApiError) as exc:
        client.files_delete("cwic-store", "x", token=TOKEN)
    assert not isinstance(exc.value, TapisTransientError)


def test_files_download_to_streams_and_is_atomic(tmp_path):
    target = str(tmp_path / "out.dat")
    client, session = make_client(default=FakeResponse(200, chunks=[b"aaa", b"bbb", b"ccc"]))

    client.files_download_to("cwic-store", "archive/out.dat", target, token=TOKEN)

    assert open(target, "rb").read() == b"aaabbbccc"
    assert not os.path.exists(target + ".part")
    assert session.last["url"] == f"{BASE}/v3/files/content/cwic-store/archive/out.dat"
    assert session.last["stream"] is True

    # A mid-stream failure must leave nothing at the destination.
    broken = str(tmp_path / "broken.dat")
    client, _ = make_client(
        default=FakeResponse(200, chunks=[b"aaa", requests.exceptions.ChunkedEncodingError("cut")]),
    )
    with pytest.raises(TapisTransientError):
        client.files_download_to("cwic-store", "p", broken, token=TOKEN, retries=0, sleep=lambda s: None)
    assert not os.path.exists(broken)
    assert not os.path.exists(broken + ".part")


def test_files_download_to_leaves_no_part_file_after_a_permanent_failure(tmp_path):
    target = str(tmp_path / "out.dat")
    client, _ = make_client(default=FakeResponse(200, chunks=[b"aaa", requests.exceptions.SSLError("cert")]))

    with pytest.raises(TapisApiError) as exc:
        client.files_download_to("s", "p", target, token=TOKEN, sleep=lambda s: None)

    assert not isinstance(exc.value, TapisTransientError)
    assert not os.path.exists(target)
    assert not os.path.exists(target + ".part")


def test_files_download_to_retries_transient(tmp_path):
    target = str(tmp_path / "out.dat")
    responses = [
        FakeResponse(503, text="busy"),
        FakeResponse(200, chunks=[b"x", requests.exceptions.ConnectionError("reset")]),
        FakeResponse(200, chunks=[b"he", b"llo"]),
    ]
    sleeps: list[float] = []
    client, session = make_client(handler=lambda m, u, k: responses.pop(0))

    client.files_download_to("s", "p", target, token=TOKEN, sleep=sleeps.append)

    assert open(target, "rb").read() == b"hello"
    assert len(session.calls) == 3
    assert len(sleeps) == 2

    # Non-transient errors are not retried; exhausting retries re-raises.
    client, session = make_client(default=FakeResponse(404, {"message": "missing"}))
    with pytest.raises(TapisApiError):
        client.files_download_to("s", "p", target, token=TOKEN, sleep=sleeps.append)
    assert len(session.calls) == 1

    client, session = make_client(default=FakeResponse(500, text="boom"))
    with pytest.raises(TapisTransientError):
        client.files_download_to("s", "p", target, token=TOKEN, retries=2, sleep=sleeps.append)
    assert len(session.calls) == 3


def test_files_upload_from_streams(tmp_path):
    source = tmp_path / "in.dat"
    source.write_bytes(b"payload-bytes")
    seen = {}

    def handler(method, url, kwargs):
        body = kwargs["data"]
        seen["content_type"] = kwargs["headers"]["Content-Type"]
        seen["body"] = body.read()
        return FakeResponse(200, {"status": "success"})

    client, session = make_client(handler=handler)

    client.files_upload_from("cwic-store", "jobs/5-0/in.dat", str(source), token=TOKEN)

    call = session.last
    assert call["method"] == "post"
    assert call["url"] == f"{BASE}/v3/files/ops/cwic-store/jobs/5-0/in.dat"
    assert call["headers"]["X-Tapis-Token"] == TOKEN
    assert seen["content_type"].startswith("multipart/form-data")
    assert b"payload-bytes" in seen["body"]
    assert b'filename="in.dat"' in seen["body"]
    assert "files" not in call


@pytest.mark.parametrize("status", [401, 429, 500, 502, 503])
def test_transient_status_codes_classified(status):
    client, _ = make_client(default=FakeResponse(status, text="x"))
    with pytest.raises(TapisTransientError) as exc:
        client.get_status("JOB-1", token=TOKEN)
    assert isinstance(exc.value, TapisApiError)
    assert exc.value.status == status
    assert TOKEN not in str(exc.value)


@pytest.mark.parametrize("status", [400, 403, 404])
def test_non_transient_status_codes_stay_plain(status):
    client, _ = make_client(default=FakeResponse(status, text="x"))
    with pytest.raises(TapisApiError) as exc:
        client.get_status("JOB-1", token=TOKEN)
    assert not isinstance(exc.value, TapisTransientError)


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ConnectionError("refused"),
        requests.exceptions.Timeout("slow"),
        requests.exceptions.ChunkedEncodingError("cut"),
        ConnectionResetError("reset"),
        TimeoutError("timed out"),
    ],
)
def test_transient_errors_classified(error):
    def handler(method, url, kwargs):
        raise error

    client, _ = make_client(handler=handler)
    with pytest.raises(TapisTransientError) as exc:
        client.files_list("s", "p", token=TOKEN)
    assert TOKEN not in str(exc.value)


def test_files_upload_from_body_has_length_and_reads_in_pieces(tmp_path):
    source = tmp_path / "big.dat"
    source.write_bytes(b"0123456789" * 50)
    seen: dict[str, Any] = {}

    def handler(method, url, kwargs):
        body = kwargs["data"]
        seen["length"] = len(body)
        pieces = []
        while True:
            piece = body.read(7)
            if not piece:
                break
            assert len(piece) <= 7
            pieces.append(piece)
        seen["body"] = b"".join(pieces)
        seen["boundary"] = kwargs["headers"]["Content-Type"].split("boundary=")[1]
        return FakeResponse(200, {"status": "success"})

    client, _ = make_client(handler=handler)
    client.files_upload_from("s", "d/big.dat", str(source), token=TOKEN)

    assert seen["length"] == len(seen["body"])
    assert seen["body"].endswith(b"0123456789\r\n--" + seen["boundary"].encode() + b"--\r\n")
    assert seen["body"].count(b"0123456789" * 50) == 1


def test_error_responses_are_closed():
    closed = []

    class Closable(FakeResponse):
        def close(self):
            closed.append(True)

    client, _ = make_client(default=Closable(503, text="busy"))
    with pytest.raises(TapisTransientError):
        client.files_download_to("s", "p", "/nonexistent-dir/x", token=TOKEN, retries=0)
    assert closed == [True]


def test_2xx_with_non_json_body_is_transient():
    client, _ = make_client(default=FakeResponse(200, text="<html>gateway</html>"))
    with pytest.raises(TapisTransientError) as exc:
        client.get_status("JOB-1", token=TOKEN)
    assert "gateway" not in str(exc.value)


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.InvalidURL("bad"),
        requests.exceptions.MissingSchema("bad"),
        requests.exceptions.InvalidSchema("bad"),
        requests.exceptions.SSLError("cert"),
    ],
)
def test_config_transport_errors_are_not_transient(error):
    def handler(method, url, kwargs):
        raise error

    client, _ = make_client(handler=handler)
    with pytest.raises(TapisApiError) as exc:
        client.get_status("JOB-1", token=TOKEN)
    assert not isinstance(exc.value, TapisTransientError)


def test_content_decoding_error_is_transient():
    def handler(method, url, kwargs):
        raise requests.exceptions.ContentDecodingError("gzip")

    client, _ = make_client(handler=handler)
    with pytest.raises(TapisTransientError):
        client.get_status("JOB-1", token=TOKEN)


@pytest.mark.parametrize("token", ["\nSYNTHETIC-TOKEN-XYZ", "SYNTHETIC-TOKEN-XYZ\n", "SYNTH\r\nSYNTHETIC-TOKEN-XYZ"])
def test_rejected_header_never_reaches_a_traceback_or_log(token, caplog):
    # A real requests session: it refuses the header value before connecting, and
    # its exception message quotes the value.
    client = TapisClient("http://127.0.0.1:9", TENANT, timeout=2)
    with pytest.raises(TapisApiError) as exc_info:
        client.get_status("JOB-1", token=token)

    formatted = "".join(traceback.format_exception(exc_info.value))
    assert "SYNTHETIC-TOKEN-XYZ" not in formatted
    with caplog.at_level(logging.ERROR):
        logging.getLogger(__name__).error("status check failed", exc_info=exc_info.value)
    assert "status check failed" in caplog.text
    assert "SYNTHETIC-TOKEN-XYZ" not in caplog.text
