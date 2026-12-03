#!/bin/bash
# Build the Pulsar venv that Tapis jobs on LS6 run pulsar-submit from.
#   bash bootstrap_pulsar_env.sh <pulsar_version> [galaxy_version]
# pulsar-app, not pulsar-galaxy-lib: the far side needs the galaxy-* packages
# that only pulsar-app declares. Pin galaxy_version to Galaxy's own release.
# Creates $WORK/galaxy-pulsar/venv-<pulsar_version>. Safe to rerun.
set -euo pipefail

PULSAR_VERSION=${1:?usage: bootstrap_pulsar_env.sh <pulsar_version> [galaxy_version]}
GALAXY_VERSION=${2:-}

# The module system isn't set -u clean.
set +u
module load python/3.12.11
set -u

VENV="$WORK/galaxy-pulsar/venv-$PULSAR_VERSION"
mkdir -p "$(dirname "$VENV")"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip

PKGS=("pulsar-app==$PULSAR_VERSION")
if [ -n "$GALAXY_VERSION" ]; then
    for p in galaxy-util galaxy-tool-util galaxy-job-metrics galaxy-objectstore; do
        PKGS+=("$p==$GALAXY_VERSION")
    done
fi
"$VENV/bin/pip" install -q "${PKGS[@]}"

echo "pulsar-app $("$VENV/bin/python" -c 'import importlib.metadata as m; print(m.version("pulsar-app"))')"
echo "galaxy-util $("$VENV/bin/python" -c 'import importlib.metadata as m; print(m.version("galaxy-util"))')"
"$VENV/bin/python" -c 'import pulsar.main, pulsar.manager_endpoint_util, pulsar.scripts.submit_util, galaxy.util, galaxy.tool_util, galaxy.job_metrics, galaxy.objectstore'
echo "venv ok: $VENV"
