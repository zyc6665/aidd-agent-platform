#!/usr/bin/env bash
# Build from a temporary context without overwriting files in the checkout.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
adaptor_src="${here}/../../../kubernetes/model-image-template/platform_adaptor"
shared_dir="${here}/../../shared"
vendor_src="${GNINA_VENDOR_DIR:-${here}/vendor}"
entry_src="${here}/gnina_platform.py"
dockerfile_src="${here}/Dockerfile"

for required in "$adaptor_src" "$shared_dir/template_docking.py" "$shared_dir/pharmacophore.py" \
    "$entry_src" "$dockerfile_src"; do
    if [[ ! -e "$required" ]]; then
        echo "missing build input: $required" >&2
        exit 1
    fi
done

if [[ ! -f "${vendor_src}/libtorch.zip" ]]; then
    printf 'Missing offline artifact: %s/libtorch.zip\n' "$vendor_src" >&2
    exit 1
fi

context="$(mktemp -d)"
trap 'rm -rf -- "$context"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "${context}/shared"
cp -R "$adaptor_src" "${context}/platform_adaptor"
cp "$shared_dir/template_docking.py" "$shared_dir/pharmacophore.py" "${context}/shared/"
cp -RL "$vendor_src" "${context}/vendor"
cp "$dockerfile_src" "$entry_src" "$context/"

docker build "$@" "$context"
