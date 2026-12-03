"""Raw Tapis v3 REST client for the jobs, files and permissions surface.

Deliberately thin -- modeled on the inner ``Godocker`` class in Galaxy's
``godocker.py`` runner (http verb wrappers + a token header + status-code
checking) rather than on ``tapipy``, which is an OpenAPI-generated heavyweight
that version-couples to the spec for a surface this small (design doc, Package
layout section).

Every Tapis v3 response is the same envelope -- ``{status, message, version,
commit, build, metadata, result}`` -- so success methods return the unwrapped
``result``. Non-2xx raises :class:`TapisApiError`, carrying the parsed envelope
so the runner can surface Tapis's own ``message``.

Paths and payloads here were verified against the Tapis v3 OpenAPI specs
(tapis-project/openapi-jobs ``JobsAPI.yaml`` and tapis-project/openapi-files
``FilesAPI.yaml``), not just the prose docs. Notable spec facts that differ from
a naive reading:

* Job sharing is ``POST /v3/jobs/{jobUuid}/share`` with body
  ``{grantee, jobResource:[...], jobPermission}`` -- there is no
  ``/v3/jobs/share/{uuid}`` route.
* File permissions live under ``/v3/files/permissions/...`` (not ``/perms/``);
  grant is a POST body, revoke is a DELETE with a ``username`` query param.
* ``MKDIR`` is ``POST /v3/files/ops/{systemId}`` with a ``{"path": ...}`` body --
  the directory is named in the body, not the URL.

The module imports without Galaxy: the production ``requests`` session is built
lazily from ``galaxy.util.requests`` only when no session is injected, so unit
tests can pass a fake.
"""

from __future__ import annotations

import base64
import contextlib
import os
import time
import uuid
from collections.abc import Callable
from datetime import (
    datetime,
    timedelta,
    UTC,
)
from typing import (
    Any,
    cast,
)
from urllib.parse import quote

import requests

from galaxy.util.requests import RetrySession

__all__ = ("TapisApiError", "TapisClient", "TapisTransientError")

# 401 is transient because service/user tokens expire and get refreshed between
# polls; it must not be read as a permanent failure of the job.
_TRANSIENT_STATUSES = frozenset({401, 429})
_TRANSPORT_ERRORS = (requests.exceptions.RequestException, ConnectionError, TimeoutError)
_TRANSIENT_TRANSPORT_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
    ConnectionError,
    TimeoutError,
)
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024


def _transport_error(exc: Exception) -> TapisApiError:
    """Classify a transport failure; only ones that can clear on their own are transient.

    Config-type failures (bad URL, TLS verification) would otherwise keep a job
    watched forever. Type name only in the message: request exception text can
    embed the URL and headers.
    """
    message = f"transport error: {type(exc).__name__}"
    # SSLError subclasses ConnectionError in requests but is a configuration problem.
    if isinstance(exc, _TRANSIENT_TRANSPORT_ERRORS) and not isinstance(exc, requests.exceptions.SSLError):
        return TapisTransientError(0, message)
    return TapisApiError(0, message)


class _MultipartFileBody:
    """File-like multipart/form-data body for one file, read lazily.

    Exposes ``read`` and ``__len__`` so requests sends a Content-Length rather
    than chunked encoding, without buffering the file.
    """

    def __init__(self, filename: str, fileobj: Any):
        boundary = uuid.uuid4().hex
        self.content_type = f"multipart/form-data; boundary={boundary}"
        safe_name = filename.replace('"', "%22").replace("\r", "").replace("\n", "")
        preamble = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        epilogue = f"\r\n--{boundary}--\r\n".encode()
        file_size = os.fstat(fileobj.fileno()).st_size
        self._fileobj = fileobj
        self._parts: list[bytes] = [preamble]
        self._epilogue = epilogue
        self._file_done = False
        self._length = len(preamble) + file_size + len(epilogue)

    def __len__(self) -> int:
        return self._length

    def read(self, size: int = -1) -> bytes:
        out = b""
        while size < 0 or len(out) < size:
            if self._parts:
                chunk = self._parts.pop(0)
            elif not self._file_done:
                want = _DOWNLOAD_CHUNK_SIZE if size < 0 else size - len(out)
                chunk = self._fileobj.read(want)
                if not chunk:
                    self._file_done = True
                    self._parts.append(self._epilogue)
                    continue
            else:
                break
            if size >= 0 and len(out) + len(chunk) > size:
                keep = size - len(out)
                self._parts.insert(0, chunk[keep:])
                chunk = chunk[:keep]
            out += chunk
        return out


class TapisApiError(Exception):
    """A non-2xx response from a Tapis v3 endpoint.

    ``body`` is the parsed JSON envelope when the error response had one (so the
    runner can inspect ``message``/``result``), else ``None``.
    """

    def __init__(self, status: int, message: str, body: Any | None = None):
        self.status = status
        self.message = message
        self.body = body
        super().__init__(f"Tapis API error {status}: {message}")


class TapisTransientError(TapisApiError):
    """A condition that may clear on its own: 401/429/5xx, connection errors, timeouts.

    Callers that must keep a Galaxy job "watched" catch this one type instead of
    enumerating status codes. Transport failures carry ``status`` 0.
    """


class TapisClient:
    """Transport-agnostic Tapis v3 client.

    ``base_url`` is the tenant base (e.g. ``https://cfde.tapis.io``); every path
    below is rooted at ``{base_url}/v3``. ``tenant`` is retained for logging and
    for callers that need it -- Tapis derives the acting tenant from the token,
    not from a header. ``session`` is any object exposing
    ``get/post/put/delete(url, **kwargs)`` returning a response with
    ``status_code``, ``.json()``, ``.text`` and ``.content``; when omitted a
    ``galaxy.util.requests.RetrySession`` is built lazily on first use.
    """

    def __init__(
        self,
        base_url: str,
        tenant: str,
        *,
        session: Any | None = None,
        verify_ssl: bool = True,
        timeout: float = 60.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.tenant = tenant
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self._session = session

    # -- transport -------------------------------------------------------

    def _get_session(self) -> Any:
        # RetrySession gives us the same retry/verify/timeout posture godocker.py relies on.
        if self._session is None:
            self._session = RetrySession()
        return self._session

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    def _seg(value: str) -> str:
        # Files paths are relative to the system rootDir and legitimately contain
        # slashes, so preserve "/" while escaping everything else.
        return quote(value.strip("/"), safe="/")

    def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: Any | None = None,
        files: Any | None = None,
        headers: dict[str, Any] | None = None,
        stream: bool = False,
    ) -> Any:
        hdrs: dict[str, str] = dict(headers or {})
        if token is not None:
            hdrs["X-Tapis-Token"] = token
        kwargs: dict[str, Any] = {"headers": hdrs, "timeout": self.timeout, "verify": self.verify_ssl}
        if params is not None:
            kwargs["params"] = params
        if json_body is not None:
            kwargs["json"] = json_body
        if data is not None:
            kwargs["data"] = data
        if files is not None:
            kwargs["files"] = files
        if stream:
            kwargs["stream"] = True
        try:
            resp = getattr(self._get_session(), method)(self._url(path), **kwargs)
        except _TRANSPORT_ERRORS as exc:
            raise _transport_error(exc) from exc
        try:
            self._check(resp)
        except TapisApiError:
            # A streamed response holds its pooled connection until closed.
            close = getattr(resp, "close", None)
            if close is not None:
                close()
            raise
        return resp

    @staticmethod
    def _check(resp: Any) -> None:
        code = resp.status_code
        if 200 <= code < 300:
            return
        body: Any | None = None
        message = getattr(resp, "text", "") or f"HTTP {code}"
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 -- error bodies are not always JSON
            body = None
        if isinstance(body, dict) and body.get("message"):
            message = body["message"]
        if code in _TRANSIENT_STATUSES or code >= 500:
            raise TapisTransientError(code, message, body)
        raise TapisApiError(code, message, body)

    @staticmethod
    def _unwrap(resp: Any) -> Any:
        try:
            payload = resp.json()
        except ValueError as exc:
            # A 2xx with an HTML or truncated body is a proxy/gateway hiccup.
            raise TapisTransientError(resp.status_code, "invalid JSON in response") from exc
        if isinstance(payload, dict):
            return payload.get("result")
        return payload

    # -- jobs ------------------------------------------------------------

    def submit_job(self, request: dict[str, Any], *, token: str) -> dict[str, Any]:
        resp = self._request("post", "/v3/jobs/submit", token=token, json_body=request)
        return self._unwrap(resp) or {}

    def get_system(self, system_id: str, *, token: str) -> dict[str, Any]:
        # resolveEffectiveUser=false is meant to return effectiveUserId as
        # configured, but some deployments resolve ${apiUserId} anyway; the
        # caller checks isDynamicEffectiveUser first.
        resp = self._request(
            "get",
            f"/v3/systems/{self._seg(system_id)}",
            token=token,
            params={"resolveEffectiveUser": "false"},
        )
        return self._unwrap(resp) or {}

    def get_status(self, uuid: str, *, token: str) -> dict[str, Any]:
        # result is JobStatusDisplay {status, condition}. remoteOutcome /
        # remoteResultInfo live on the full record (get_job), not here.
        resp = self._request("get", f"/v3/jobs/{quote(uuid, safe='')}/status", token=token)
        return self._unwrap(resp) or {}

    def get_job(self, uuid: str, *, token: str) -> dict[str, Any]:
        resp = self._request("get", f"/v3/jobs/{quote(uuid, safe='')}", token=token)
        return self._unwrap(resp) or {}

    def get_history(self, uuid: str, *, token: str) -> list[dict[str, Any]]:
        resp = self._request("get", f"/v3/jobs/{quote(uuid, safe='')}/history", token=token)
        return self._unwrap(resp) or []

    def cancel_job(self, uuid: str, *, token: str) -> None:
        # cancelJob declares a requestBody; send an empty object so the endpoint
        # never rejects a missing body.
        self._request("post", f"/v3/jobs/{quote(uuid, safe='')}/cancel", token=token, json_body={})

    def share_job_history(self, uuid: str, grantee: str, *, token: str) -> None:
        # Read-only JOB_HISTORY share so the service identity can poll a job it
        # does not own (design doc, Monitoring authorization). jobResource is an
        # array per ReqShareJob.
        body = {"grantee": grantee, "jobResource": ["JOB_HISTORY"], "jobPermission": "READ"}
        self._request("post", f"/v3/jobs/{quote(uuid, safe='')}/share", token=token, json_body=body)

    def search_jobs_by_tag(self, tag: str, *, token: str) -> list[dict[str, Any]]:
        # Tag-based reconciliation of orphaned submissions (design doc, Submit
        # idempotency). Uses the documented POST /v3/jobs/search mechanism with an
        # SQL-like ``search`` condition list rather than a made-up GET operator.
        #
        # TODO(live-tenant): the exact operator for matching a value inside the
        # ``tags`` array is NOT captured in the Tapis v3 OpenAPI spec (Jobs search
        # is freeform). ``.in.`` is the documented list-membership operator;
        # confirm against a real tenant whether ``tags.in.<tag>`` (or
        # ``.contains.``) is correct, and whether the monitoring identity needs
        # ``listType=SHARED_JOBS`` to see jobs it was only JOB_HISTORY-shared on.
        # Errors propagate deliberately. An empty list means "searched, found
        # nothing", which callers read as permission to submit; collapsing a failed
        # search into [] would assert that no prior job exists when we do not know,
        # producing the duplicate submission the search was meant to prevent. The
        # caller must distinguish "no match" from "could not tell" and fail closed.
        resp = self._request(
            "post",
            "/v3/jobs/search",
            token=token,
            json_body={"search": [f"tags.in.{tag}"]},
        )
        return self._unwrap(resp) or []

    # -- files ops -------------------------------------------------------

    def files_mkdir(self, system_id: str, path: str, *, token: str) -> None:
        self._request(
            "post",
            f"/v3/files/ops/{self._seg(system_id)}",
            token=token,
            json_body={"path": path},
        )

    def files_upload(self, system_id: str, path: str, content: bytes, *, token: str) -> None:
        # Uploaded at {path} regardless of the multipart filename (FilesAPI
        # insert); we still supply a name so the multipart part is well-formed.
        filename = path.rstrip("/").rsplit("/", 1)[-1] or "upload"
        self._request(
            "post",
            f"/v3/files/ops/{self._seg(system_id)}/{self._seg(path)}",
            token=token,
            files={"file": (filename, content)},
        )

    # Tapis Files listing is paged and defaults to 1000 entries. Without paging,
    # any archived directory holding more than a page silently truncates -- and a
    # partial output set reconstructed with no error is worse than a failure, so
    # page explicitly until a short page comes back.
    FILES_LIST_PAGE_SIZE = 1000

    def files_list(
        self,
        system_id: str,
        path: str,
        *,
        token: str,
        page_size: int | None = None,
        max_entries: int = 200_000,
    ) -> list[dict[str, Any]]:
        """List one directory level, following pagination to the end.

        ``max_entries`` is a runaway guard: if a listing exceeds it we raise
        rather than silently return a partial tree, because callers use this to
        decide what outputs exist.
        """
        limit = page_size or self.FILES_LIST_PAGE_SIZE
        url = f"/v3/files/ops/{self._seg(system_id)}/{self._seg(path)}"
        entries: list[dict[str, Any]] = []
        offset = 0
        while True:
            resp = self._request(
                "get",
                url,
                token=token,
                params={"limit": limit, "offset": offset},
            )
            page = self._unwrap(resp) or []
            entries.extend(page)
            if len(page) < limit:
                return entries
            offset += len(page)
            if len(entries) > max_entries:
                raise TapisApiError(
                    0,
                    f"listing {system_id}:{path} exceeded {max_entries} entries; refusing to "
                    "silently return a partial directory listing",
                )

    def files_download(self, system_id: str, path: str, *, token: str) -> bytes:
        resp = self._request(
            "get",
            f"/v3/files/content/{self._seg(system_id)}/{self._seg(path)}",
            token=token,
        )
        return cast(bytes, resp.content)

    def files_delete(self, system_id: str, path: str, *, token: str) -> None:
        """Delete a file or directory; already-gone (404) counts as success."""
        try:
            self._request(
                "delete",
                f"/v3/files/ops/{self._seg(system_id)}/{self._seg(path)}",
                token=token,
            )
        except TapisApiError as exc:
            if exc.status != 404:
                raise

    def files_download_to(
        self,
        system_id: str,
        path: str,
        local_path: str,
        *,
        token: str,
        retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Stream a file to ``local_path`` without holding it in memory.

        Written to ``<local_path>.part`` and renamed on success, so a partial
        download never appears at ``local_path``. Transient failures are retried
        with exponential backoff, restarting the file from the beginning.
        """
        part_path = f"{local_path}.part"
        for attempt in range(retries + 1):
            try:
                self._download_once(system_id, path, part_path, token)
                os.replace(part_path, local_path)
                return
            except TapisTransientError:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(part_path)
                if attempt == retries:
                    raise
                sleep(min(2.0**attempt, 30.0))

    def _download_once(self, system_id: str, path: str, part_path: str, token: str) -> None:
        resp = self._request(
            "get",
            f"/v3/files/content/{self._seg(system_id)}/{self._seg(path)}",
            token=token,
            stream=True,
        )
        try:
            with open(part_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                    fh.write(chunk)
        except _TRANSPORT_ERRORS as exc:
            raise _transport_error(exc) from exc
        finally:
            close = getattr(resp, "close", None)
            if close is not None:
                close()

    def files_upload_from(self, system_id: str, path: str, local_path: str, *, token: str) -> None:
        """Streaming counterpart of :meth:`files_upload` for large local files."""
        filename = path.rstrip("/").rsplit("/", 1)[-1] or "upload"
        with open(local_path, "rb") as fh:
            # requests' own ``files=`` reads the whole file into memory, so send a
            # lazily-read body with a known length instead. RetrySession's urllib3
            # Retry does not retry POST after the request is sent (POST is not in
            # its default allowed methods), so this single-pass body is never
            # replayed exhausted; the Pulsar layer retries a whole upload instead.
            body = _MultipartFileBody(filename, fh)
            self._request(
                "post",
                f"/v3/files/ops/{self._seg(system_id)}/{self._seg(path)}",
                token=token,
                data=body,
                headers={"Content-Type": body.content_type},
            )

    # -- files permissions ----------------------------------------------

    def get_file_permission(self, system_id: str, path: str, username: str, *, token: str) -> str | None:
        resp = self._request(
            "get",
            f"/v3/files/permissions/{self._seg(system_id)}/{self._seg(path)}",
            token=token,
            params={"username": username},
        )
        result = self._unwrap(resp)
        if not isinstance(result, dict):
            return None
        perm = result.get("permission")
        return perm if perm in ("READ", "MODIFY") else None

    def grant_file_permission(self, system_id: str, path: str, username: str, permission: Any, *, token: str) -> None:
        perm = getattr(permission, "value", permission)
        self._request(
            "post",
            f"/v3/files/permissions/{self._seg(system_id)}/{self._seg(path)}",
            token=token,
            json_body={"username": username, "permission": perm},
        )

    def revoke_file_permission(self, system_id: str, path: str, username: str, *, token: str) -> None:
        # deletePermissions revokes ALL access for (system, path, username).
        self._request(
            "delete",
            f"/v3/files/permissions/{self._seg(system_id)}/{self._seg(path)}",
            token=token,
            params={"username": username},
        )

    # -- oauth2 ----------------------------------------------------------

    def client_credentials_token(self, client_id: str, client_secret: str) -> tuple[str, datetime | None]:
        """Fetch a service access token via the client-credentials grant.

        Backs :class:`~galaxy.jobs.runners.util.tapis.tokens.ServiceTokenSource`. Authenticates
        with HTTP Basic (client id/secret) -- built here rather than via a
        session ``auth=`` kwarg so any injected session works -- and posts the
        OAuth2 form grant. Returns ``(access_token, expires_at|None)``.
        """
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        resp = self._request(
            "post",
            "/v3/oauth2/tokens",
            data={"grant_type": "client_credentials"},
            headers={"Authorization": f"Basic {basic}"},
        )
        result = self._unwrap(resp) or {}
        access_obj = result.get("access_token")
        if isinstance(access_obj, dict):
            access_token = access_obj.get("access_token")
            expires_at = _parse_expiry(access_obj)
        else:
            # Tolerate a flattened shape ({"access_token": "<jwt>", ...}).
            access_token = access_obj
            expires_at = _parse_expiry(result)
        if not access_token:
            raise TapisApiError(resp.status_code, "no access_token in oauth2 response", result)
        return access_token, expires_at


def _parse_expiry(obj: dict[str, Any]) -> datetime | None:
    """Best-effort expiry from a Tapis token object (expires_at or expires_in)."""
    raw = obj.get("expires_at")
    if isinstance(raw, str) and raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            pass
    secs = obj.get("expires_in")
    if secs is not None:
        try:
            return datetime.now(UTC) + timedelta(seconds=float(secs))
        except (ValueError, TypeError):
            return None
    return None
