#!/usr/bin/env bash
set -euo pipefail

config_path="${1:-config.yaml}"
venv_path="${ROLLOUT_POC_VENV:-.venv}"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

cd "${script_dir}"

if [[ ! -f "${config_path}" ]]; then
  echo "Missing ${config_path}. Copy config.example.yaml and set the required values." >&2
  exit 2
fi

if [[ ! -x "${venv_path}/bin/python" ]]; then
  python3 -m venv "${venv_path}"
  "${venv_path}/bin/python" -m pip install -r requirements.txt
fi

exec "${venv_path}/bin/python" validator.py --config "${config_path}"
