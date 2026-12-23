#!/usr/bin/env bash

# Configure repository-managed runtime state while preserving reusable caches
# explicitly selected by the caller.
configure_rollout_environment() {
  local rollout_root="$1"

  export ROLLOUT_ROOT="${rollout_root}"
  export PYTHONPYCACHEPREFIX="${rollout_root}/cache/python"
  export PIP_CACHE_DIR="${PIP_CACHE_DIR:-${rollout_root}/cache/pip}"
  export UV_CACHE_DIR="${UV_CACHE_DIR:-${rollout_root}/cache/uv}"
  export XDG_CACHE_HOME="${XDG_CACHE_HOME:-${rollout_root}/cache/xdg}"
  export HF_HOME="${HF_HOME:-${rollout_root}/cache/huggingface}"
  export TORCH_HOME="${TORCH_HOME:-${rollout_root}/cache/torch}"
  export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-${rollout_root}/cache/triton}"
  export CUDA_CACHE_PATH="${CUDA_CACHE_PATH:-${rollout_root}/cache/cuda}"
  export VLLM_CACHE_ROOT="${VLLM_CACHE_ROOT:-${rollout_root}/cache/vllm}"
  export TMPDIR="${rollout_root}/tmp"
  export TMP="${TMPDIR}"
  export TEMP="${TMPDIR}"

  mkdir -p "${PYTHONPYCACHEPREFIX}" "${PIP_CACHE_DIR}" "${UV_CACHE_DIR}" \
    "${XDG_CACHE_HOME}" "${HF_HOME}" "${TORCH_HOME}" "${TRITON_CACHE_DIR}" \
    "${CUDA_CACHE_PATH}" "${VLLM_CACHE_ROOT}" "${TMPDIR}" "${rollout_root}/runs"
}
