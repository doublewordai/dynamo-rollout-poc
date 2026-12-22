#!/usr/bin/env bash
set -euo pipefail

config_path="${1:-config.yaml}"
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
rollout_root="${ROLLOUT_ROOT:-.rollout}"

if [[ "${rollout_root}" != /* ]]; then
  rollout_root="${script_dir}/${rollout_root}"
fi
venv_path="${rollout_root}/env"

# shellcheck source=runtime-env.sh
source "${script_dir}/runtime-env.sh"
configure_rollout_environment "${rollout_root}"

cd "${script_dir}"
mkdir -p "${PYTHONPYCACHEPREFIX}" "${PIP_CACHE_DIR}" "${UV_CACHE_DIR}" \
  "${XDG_CACHE_HOME}" "${HF_HOME}" "${TORCH_HOME}" "${TRITON_CACHE_DIR}" \
  "${CUDA_CACHE_PATH}" "${VLLM_CACHE_ROOT}" "${TMPDIR}" "${rollout_root}/runs"

if [[ ! -f "${config_path}" ]]; then
  echo "Missing ${config_path}. Copy config.example.yaml and set the required values." >&2
  exit 2
fi

if [[ ! -x "${venv_path}/bin/python" ]]; then
  python3 -m venv "${venv_path}"
  "${venv_path}/bin/python" -m pip install -r requirements.txt
fi

exec "${venv_path}/bin/python" validator.py --config "${config_path}"
