# Pulsar on LS6 for the Tapis transport

The `pulsar_tapis` runner stages a Pulsar job directory onto LS6 through the
Tapis Files API and submits a Tapis job whose wrapper runs `pulsar-submit
--wait` on the compute node. That needs a Pulsar install on LS6 the job can
reach without network access back to Galaxy. It lives in a shared venv on
`$WORK`:

    $WORK/galaxy-pulsar/venv-<pulsar_version>

Point the runner's `pulsar_venv` param at it.

## Building it

On an LS6 login node:

    bash bootstrap_pulsar_env.sh 0.16.2 26.1.2

The first argument is the Pulsar version, and must match the
`pulsar-galaxy-lib` in Galaxy's own venv. The second pins the `galaxy-*`
packages to Galaxy's release. It's safe to rerun; delete the venv first to
rebuild from scratch.

It installs `pulsar-app`, not `pulsar-galaxy-lib`. The far side imports
`galaxy.tool_util`, `galaxy.job_metrics` and `galaxy.objectstore`, which only
`pulsar-app` declares.

Built and checked on 2026-12-02:

- `pulsar-app==0.16.2`
- `galaxy-util`, `galaxy-tool-util`, `galaxy-job-metrics` and
  `galaxy-objectstore`, all `==26.1.2`
- Python 3.12.13, from `module load python/3.12.11`

On a development-queue compute node, the venv's python imports everything and
runs `pulsar-submit` without the python module loaded. The wrapper doesn't
load it.

## LS6 traps the wrapper already handles

- `module load tacc-apptainer` is a shell function. It only takes effect when
  it's a bare line in the job's own shell; piping it (`| tail`) runs it in a
  subshell and `apptainer` stays missing.
- Apptainer is compute-node only and non-setuid. It unpacks images in
  `APPTAINER_TMPDIR`, which must be `/tmp`: on BeeGFS `$SCRATCH` the unpack
  fails with "unpriv.link ... operation not permitted".
  `APPTAINER_CACHEDIR=$SCRATCH/apptainer-cache` keeps pulls between jobs.
- XALT preloads `libxalt_init.so` into every process, which breaks older
  container images with GLIBC errors. The wrapper runs `module unload xalt`
  first.
- TACC's `sbatch` prints a banner, so `--parsable` output isn't just the job
  id. This only matters for manual testing.
- Jobs run with umask 0077.

The system `python3` on compute nodes is 3.9.7. The wrapper's last check uses
it, so a broken venv can't report success.

## Example job configuration

The runner plugin, with OIDC tokens from users' linked TACC accounts:

```yaml
runners:
    pulsar_tapis:
        load: galaxy.jobs.runners.pulsar_tapis:PulsarTapisJobRunner
        tapis_base_url: https://cfde.tapis.io
        tapis_tenant: cfde
        token_source: oidc
        exec_system_id: <your-ls6-system>
        generic_app_id: <your-generic-app>
        generic_app_version: "0.1"
        pulsar_venv: /work/<group>/<user>/ls6/galaxy-pulsar/venv-0.16.2
        # Each user's job directories go under $SCRATCH/<jobs_subdir>; set
        # jobs_directory instead to put every user's under one fixed path.
        jobs_subdir: galaxy/pulsar
        # Seconds between Tapis status checks for each job (default 30,
        # minimum 5). Every check is a Jobs API call as the job's owner.
        tapis_status_poll_interval: 30
        # Seconds a watched job's owner may go without a usable Tapis token
        # (refresh failing, an expired static token) before Galaxy fails the
        # job (default 21600). Tapis outages don't count toward it.
        tapis_token_error_grace: 21600
```

Jobs run as Slurm BATCH jobs on compute nodes. A destination sets its queue,
allocation and limits in `tapis_job_params`:

```yaml
execution:
    environments:
        tapis_ls6:
            runner: pulsar_tapis
            tapis_job_params:
                execSystemLogicalQueue: development # or normal
                schedulerOptions: "-A <allocation>"
                maxMinutes: 60
```

Leave `tapis_job_params.jobType` unset: `FORK` would run jobs on the login node.

A destination that runs tools in Apptainer containers of their biocontainers
images:

```yaml
execution:
    environments:
        tapis_ls6:
            runner: pulsar_tapis
            singularity_enabled: true
            singularity_cmd: apptainer
            container_resolvers:
                - type: mulled_singularity
                  auto_install: false
            singularity_volumes: "$job_directory/tool_script.sh:ro,$job_directory/inputs:ro,$job_directory/configs:ro,$job_directory/unstructured:ro,$job_directory/outputs:rw,$tool_directory:ro,$working_directory:rw,$_GALAXY_JOB_TMP_DIR:rw"
```

Set `singularity_volumes` explicitly. Galaxy's default volumes add host paths
such as `tool-data`, which don't exist on LS6, and the runner fails any job
whose container binds a path outside the job's own Pulsar directory, `/cvmfs`
or `/tmp`. List other shared paths in the destination's
`tapis_allowed_bind_prefixes`. Don't bind `$job_directory` itself: that would
give the tool the `_tapis/` directory and its launch file.

With `auto_install: false`, `mulled_singularity` names each tool's image as
`docker://quay.io/biocontainers/...`, and Apptainer pulls it on the compute
node into `APPTAINER_CACHEDIR`. If Galaxy's own singularity image cache already
has the image, the resolver returns that file's Galaxy-host path instead, and
the runner refuses it unless the path is under `/cvmfs` or an allowed prefix.

The runner trusts bind sources that start with `$`, such as
`$_GALAXY_JOB_TMP_DIR`: the job's shell fills them in on LS6, so Galaxy can't
check them.

## Known limitations

Each job's Pulsar directory is `<jobs directory>/<Galaxy job id>`, and the
runner empties it before staging a job into it, since a Galaxy whose database
was reset reuses job ids. Two Galaxy instances must therefore never share a
TACC account with the same `jobs_subdir` (or `jobs_directory`): their job ids
collide, and one would delete the other's running jobs' files. Give each
instance its own `jobs_subdir`.

Interactive tools aren't supported on this runner. Galaxy stops them with
`stop_without_failing`, and a job stopped that way collects no outputs.

A stopped job's Tapis job is cancelled at its next status check, so the cancel
can lag by up to one `tapis_status_poll_interval`. A cancel that can't reach
Tapis, or finds no usable token, is retried once an interval for an hour.

The runner stores `outputs_to_working_directory: false` in each job's
destination params. Galaxy merges a job's earlier destination params into its
resubmit target, so a `resubmit` that sends a job to another runner carries
that value along. Set `outputs_to_working_directory` explicitly on such a
target if it needs something else.
