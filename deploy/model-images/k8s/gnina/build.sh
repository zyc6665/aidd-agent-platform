#!/usr/bin/env bash
# Build from a temporary context without overwriting files in the checkout.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
adaptor_src="${here}/../../../kubernetes/model-image-template/platform_adaptor"
shared_src="${here}/../../shared/template_docking.py"
vendor_src="${GNINA_VENDOR_DIR:-${here}/vendor}"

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
cp "$shared_src" "${context}/shared/template_docking.py"
cp -RL "$vendor_src" "${context}/vendor"
cp "${here}/Dockerfile" "${here}/gnina_platform.py" "$context/"

docker build "$@" "$context"
