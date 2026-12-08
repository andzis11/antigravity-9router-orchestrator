#!/usr/bin/env bash
set -euo pipefail

PLUGIN_DIR="${HOME}/.gemini/config/plugins/9router-orchestrator"
CONFIG_DIR="${HOME}/.config/9router-orchestrator"
CACHE_DIR="${HOME}/.cache/9router-orchestrator"

if [[ -d "${PLUGIN_DIR}" ]]; then
  rm -rf "${PLUGIN_DIR}"
  echo "[OK] Removed plugin directory: ${PLUGIN_DIR}"
else
  echo "[INFO] Plugin directory not present: ${PLUGIN_DIR}"
fi

if [[ "${1:-}" == "--purge" ]]; then
  rm -rf "${CONFIG_DIR}" "${CACHE_DIR}"
  echo "[OK] Purged local config and session cache."
else
  echo "[INFO] Kept ${CONFIG_DIR} (pass --purge to remove local config and session cache)."
fi
