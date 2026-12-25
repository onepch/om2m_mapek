#!/bin/sh
set -eu
# Equinox writes its cache and database. Use a private copy per container.
OM2M_DIR=$(mktemp -d /tmp/om2m.XXXXXX)
export OM2M_DIR
for role in in-cse mn-cse; do
    cp -R "/opt/source/$role" "$OM2M_DIR/$role"
    chmod -R u+rwX "$OM2M_DIR/$role"
done
export MPLCONFIGDIR="$(mktemp -d /tmp/matplotlib.XXXXXX)"
exec python run_cse.py "$@"
