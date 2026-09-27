"""Support code for the Tapis v3 job runner (``galaxy.jobs.runners.tapis``).

The manifest is the single source of truth for a staged job; everything else is
built from it:

    manifest            -- staged files, expected outputs and the remote layout
    compute_environment -- records every remote path rewrite into the manifest
    surface             -- the supported-execution-surface gate
    staging             -- manifest -> fileInputs; grant leases; control-file upload
    outputs             -- Tapis archive -> local job dir reconstruction
    job_state           -- TapisJobState
    reconcile           -- tag-based orphan/duplicate reconciliation
    tokens              -- pluggable per-user Tapis token source
    client              -- raw Tapis v3 REST client (jobs / files / systems perms)
    states              -- Tapis -> Galaxy state + failure-condition routing
    signing             -- ed25519 launcher-wrapper signing
    validate            -- offline validation against the vendored Tapis schema

``tapisjob_app.sh`` and ``app-definition.json`` are the launcher app an operator
registers with Tapis once; the runner submits jobs against it.
"""
