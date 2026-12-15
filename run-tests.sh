#!/usr/bin/env bash
set -euo pipefail

venv_path="${ROLLOUT_POC_VENV:-.venv}"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

cd "${script_dir}"

if [[ ! -x "${venv_path}/bin/python" ]]; then
  python3 -m venv "${venv_path}"
  "${venv_path}/bin/python" -m pip install -r requirements.txt
fi

exec "${venv_path}/bin/python" -m unittest discover -s tests -v
