#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
release=eclipse-om2m-v1-4-1
base=${OM2M_DIR:-"$PWD/../$release/$release"}
for role in in-cse mn-cse; do
    for file in start.sh configuration/config.ini; do
        if [[ ! -r "$base/$role/$file" ]]; then
            echo "Cannot read $base/$role/$file. Check OM2M_DIR." >&2
            exit 1
        fi
    done
done
export OM2M_DIR="$(cd "$base" && pwd -P)"
mkdir -p results
docker_cmd=(docker)
if ! docker info >/dev/null 2>&1; then
    docker_cmd=(sudo --preserve-env=OM2M_DIR docker)
fi
exec "${docker_cmd[@]}" compose run --build --rm -T \
    --user "$(id -u):$(id -g)" experiment "$@"
