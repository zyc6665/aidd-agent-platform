#!/usr/bin/env bash
# Build from a temporary context so local files are never overwritten.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
adaptor_src="${here}/../../../kubernetes/model-image-template/platform_adaptor"
shared_src="${here}/../../shared/template_docking.py"
entry_src="${here}/vina_platform.py"
dockerfile_src="${here}/Dockerfile"

for required in "$adaptor_src" "$shared_src" "$entry_src" "$dockerfile_src"; do
    if [[ ! -e "$required" ]]; then
        echo "missing build input: $required" >&2
        exit 1
    fi
done
if ! command -v docker >/dev/null 2>&1; then
    echo "docker is required to build the Vina image" >&2
    exit 1
fi

context="$(mktemp -d)"
trap 'rm -rf -- "$context"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "${context}/shared"
cp -R "$adaptor_src" "${context}/platform_adaptor"
cp "$shared_src" "${context}/shared/template_docking.py"
cp "$dockerfile_src" "$entry_src" "$context/"

docker build "$@" "$context"
