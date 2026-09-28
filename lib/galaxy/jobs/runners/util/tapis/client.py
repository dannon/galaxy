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
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from typing import (
    Any,
    cast,
)
from urllib.parse import quote

from galaxy.util.requests import RetrySession

__all__ = ("TapisApiError", "TapisClient")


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
        resp = getattr(self._get_session(), method)(self._url(path), **kwargs)
        self._check(resp)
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
        raise TapisApiError(code, message, body)

    @staticmethod
    def _unwrap(resp: Any) -> Any:
        payload = resp.json()
        if isinstance(payload, dict):
            return payload.get("result")
        return payload

    # -- jobs ------------------------------------------------------------

    def submit_job(self, request: dict[str, Any], *, token: str) -> dict[str, Any]:
        resp = self._request("post", "/v3/jobs/submit", token=token, json_body=request)
        return self._unwrap(resp) or {}

    def get_system(self, system_id: str, *, token: str) -> dict[str, Any]:
        # resolveEffectiveUser=false returns effectiveUserId as configured; by
        # default Tapis substitutes the caller for ${apiUserId}, which hides
        # whether the system is per-user at all.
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
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            pass
    secs = obj.get("expires_in")
    if secs is not None:
        try:
            return datetime.now(timezone.utc) + timedelta(seconds=float(secs))
        except (ValueError, TypeError):
            return None
    return None
