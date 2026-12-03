"""Tag-based orphan/duplicate reconciliation for crashed submissions.

There is no Tapis idempotency key on ``POST /v3/jobs/submit``. If Galaxy crashes
after Tapis accepts a submission but before Galaxy commits the external id, the
run is orphaned: the job is executing under the user on LS6, but Galaxy has no
uuid to monitor it and would otherwise resubmit -- duplicating the run and its
allocation charge (design doc: "Submit idempotency").

The mitigation, per the design: write a ``submit_marker`` to the manifest
*before* the POST and stamp the request with ``tags: [galaxy-job:<id>,
galaxy-attempt:<n>]``. On recovery, when a manifest has a ``submit_marker`` but
no ``tapis_job_uuid``, search Tapis by the job tag to learn whether a job was in
fact created for this exact (job, attempt):

* 0 matches  -> Tapis never accepted it; safe to (re)submit fresh.  -> None
* 1 match    -> adopt that uuid; the runner monitors/reaps it, no resubmit.
* 2+ matches -> a duplicate already exists (a prior reconcile or submit went
  wrong). Neither blind resubmit (making a third) nor blind adopt (orphaning the
  other) is safe -- raise so ops/the caller decides.  -> ReconcileError

Pure logic: depends only on the stdlib and the dependency-free ``manifest``
module, so it is unit-testable with a fake client and no Galaxy/network.

The tag helpers here are the single definition of the reconciliation tag
vocabulary; the runner/staging that stamp the submit request MUST use
:func:`submit_tags` so what is written matches what is searched.
"""

from __future__ import annotations

import logging
from typing import (
    Any,
)

from galaxy.jobs.runners.util.tapis.manifest import TapisJobManifest

log = logging.getLogger(__name__)

JOB_TAG_NAMESPACE = "galaxy-job"
ATTEMPT_TAG_NAMESPACE = "galaxy-attempt"


def job_tag(galaxy_job_id: int | str) -> str:
    """The searchable tag identifying all Tapis jobs for a Galaxy job."""
    return f"{JOB_TAG_NAMESPACE}:{galaxy_job_id}"


def attempt_tag(attempt: int) -> str:
    """The tag distinguishing one submission attempt from a resubmit."""
    return f"{ATTEMPT_TAG_NAMESPACE}:{attempt}"


def submit_tags(galaxy_job_id: int, attempt: int) -> list[str]:
    """Tags to stamp on ``POST /v3/jobs/submit`` so reconciliation can find it."""
    return [job_tag(galaxy_job_id), attempt_tag(attempt)]


class ReconcileError(Exception):
    """Reconciliation found an ambiguous/duplicate state a human must resolve.

    ``matches`` holds the distinct Tapis job uuids found for the (job, attempt),
    so the caller can log/cancel/adopt deliberately rather than guess.
    """

    def __init__(self, message: str, *, matches: list[str]):
        self.matches = matches
        super().__init__(message)


def _token_str(token: Any) -> str:
    # Accept a ServiceTapisToken (has .access_token) or a raw bearer string, so
    # the function is trivially testable without constructing token objects.
    access = getattr(token, "access_token", None)
    return access if access is not None else str(token)


def _matching_uuids(records: Any, manifest: TapisJobManifest) -> list[str]:
    """Distinct uuids of records tagged for this exact (galaxy job, attempt).

    Requires *both* tags: searching by the job tag alone returns every attempt,
    and adopting a different attempt's job would be wrong. Client-side filtering
    also guards against a looser server-side tag match than the exact list
    membership cfde does today, and against duplicate records for one uuid.
    """
    want_job = job_tag(manifest.galaxy_job_id)
    want_attempt = attempt_tag(manifest.attempt)
    uuids: list[str] = []
    for record in records or []:
        tags = record.get("tags") or []
        if want_job in tags and want_attempt in tags:
            uuid = record.get("uuid")
            if uuid and uuid not in uuids:
                uuids.append(uuid)
    return uuids


def reconcile_job(client: Any, manifest: TapisJobManifest, service_token: Any) -> str | None:
    """Resolve a crashed submission to a uuid-to-adopt or None-to-resubmit.

    * Already-adopted manifest (has ``tapis_job_uuid``) -> that uuid, no search.
    * Pre-POST crash (no ``submit_marker``) -> None; nothing could have been
      created, so a fresh submit is safe.
    * Otherwise search by the job tag and match on (job, attempt); see
      :func:`_matching_uuids` and the 0/1/2+ policy in the module docstring.

    Side-effect free: the caller writes any adopted uuid back to the manifest and
    calls ``set_external_id`` -- keeping this pure makes it testable and lets the
    caller decide the persistence/commit ordering.

    TODO(live-tenant): confirm the service identity can actually find a user's
    job via ``/v3/jobs/search`` by tag. Monitoring another user's job needs a
    JOB_HISTORY share or tenant admin (design doc: "Monitoring authorization");
    whether tag *search* is likewise gated is a Phase-0 probe ("Tag-search
    probe"). ``search_jobs_by_tag`` asks for ``listType=MY_JOBS``, the caller's
    own jobs, so with a service token it may need SHARED_JOBS or ALL_JOBS
    instead; or reconciliation runs with the owner token while it is valid.
    """
    if manifest.tapis_job_uuid:
        return manifest.tapis_job_uuid
    if not manifest.submit_marker:
        return None

    token = _token_str(service_token)
    records = client.search_jobs_by_tag(job_tag(manifest.galaxy_job_id), token=token)
    uuids = _matching_uuids(records, manifest)

    if not uuids:
        log.info(
            "reconcile: no Tapis job for galaxy job %s attempt %s; safe to resubmit",
            manifest.galaxy_job_id,
            manifest.attempt,
        )
        return None
    if len(uuids) == 1:
        log.info(
            "reconcile: adopting Tapis job %s for galaxy job %s attempt %s",
            uuids[0],
            manifest.galaxy_job_id,
            manifest.attempt,
        )
        return uuids[0]
    raise ReconcileError(
        f"reconcile: {len(uuids)} Tapis jobs match galaxy job "
        f"{manifest.galaxy_job_id} attempt {manifest.attempt}: {uuids} -- "
        "refusing to resubmit or blindly adopt; resolve the duplicate manually",
        matches=uuids,
    )
