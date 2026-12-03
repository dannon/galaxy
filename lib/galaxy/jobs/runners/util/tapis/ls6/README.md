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
