#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -f $1 || ! -f $2 ]]; then
  printf 'Usage: bash scripts/check-installed.sh <sdk-wheel> <frozen-consumer-wheel>\n' >&2
  exit 2
fi
sdk_wheel="$(cd -- "$(dirname -- "$1")" && pwd)/$(basename -- "$1")"
consumer_wheel="$(cd -- "$(dirname -- "$2")" && pwd)/$(basename -- "$2")"
repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/toolframe-sdk-installed.XXXXXX")"
trap 'rm -rf -- "$work_dir"' EXIT

unset VIRTUAL_ENV PYTHONHOME PYTHONPATH UV_PROJECT_ENVIRONMENT
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export UV_CACHE_DIR="${UV_CACHE_DIR:-$work_dir/uv-cache}"
cd -- "$work_dir"
uv venv --python "${SDK_CI_PYTHON:-3.14.7}" runtime
python="$work_dir/runtime/bin/python"
uv pip install --python "$python" "$sdk_wheel"
uv pip check --python "$python"
"$python" -I "$repo_root/scripts/smoke_wheel.py" "$repo_root/pyproject.toml"
"$python" -I -m toolframe_sdk.worker --help

uv pip install --python "$python" "$consumer_wheel" "$sdk_wheel"
"$python" -I "$repo_root/scripts/check_compatibility_baseline.py" "$consumer_wheel"
