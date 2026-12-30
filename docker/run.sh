#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p results models
ml=false
for arg in "$@"; do
    case "$arg" in
        --help|-h|--check) ml=false; break ;;
        pair|trio|mapek-ml) ml=true ;;
    esac
done
if [[ $ml == true && ! -s models/random_forest_model.joblib ]]; then
    echo "Missing models/random_forest_model.joblib. See models/README.md." >&2
    exit 1
fi
docker_cmd=(docker)
if ! docker info >/dev/null 2>&1; then
    docker_cmd=(sudo docker)
fi
user="$(id -u):$(id -g)"
exec "${docker_cmd[@]}" compose run --build --rm -T \
    --user "$user" experiment "$@"
