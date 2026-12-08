#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="${HOME}/.gemini/config/plugins/9router-orchestrator"
PYTHON_BIN="$(command -v python3 || true)"

if [[ -z "${PYTHON_BIN}" ]]; then
  echo "[ERR] python3 was not found in PATH. Install Python 3.10+ first." >&2
  exit 1
fi

echo "[INFO] Installing 9router-orchestrator plugin to ${PLUGIN_DIR}"
mkdir -p "${PLUGIN_DIR}/scripts" "${PLUGIN_DIR}/skills/9router-orchestrator"

cp "${SCRIPT_DIR}/plugin.json" "${PLUGIN_DIR}/plugin.json"
cp "${SCRIPT_DIR}/README.md" "${PLUGIN_DIR}/README.md"
cp "${SCRIPT_DIR}/scripts/ninerouter_mcp.py" "${PLUGIN_DIR}/scripts/ninerouter_mcp.py"
cp "${SCRIPT_DIR}/scripts/setup_config.py" "${PLUGIN_DIR}/scripts/setup_config.py"
cp "${SCRIPT_DIR}/skills/9router-orchestrator/SKILL.md" "${PLUGIN_DIR}/skills/9router-orchestrator/SKILL.md"

chmod +x "${PLUGIN_DIR}/scripts/ninerouter_mcp.py" "${PLUGIN_DIR}/scripts/setup_config.py"

"${PYTHON_BIN}" - "${PYTHON_BIN}" "${PLUGIN_DIR}" <<'PY'
import json, sys
from pathlib import Path

py_bin = sys.argv[1]
plugin_dir = Path(sys.argv[2])
mcp_cfg = {
    "mcpServers": {
        "ninerouter": {
            "command": py_bin,
            "args": [str(plugin_dir / "scripts" / "ninerouter_mcp.py")],
        }
    }
}
(plugin_dir / "mcp_config.json").write_text(json.dumps(mcp_cfg, indent=2) + "\n", encoding="utf-8")
PY

echo "[OK] Plugin installed at ${PLUGIN_DIR}"
echo "[OK] Generated ${PLUGIN_DIR}/mcp_config.json using ${PYTHON_BIN}"
echo ""
echo "Next steps:"
echo "  1. Configure your local 9Router API key and models (stored locally with chmod 600):"
echo "     ${PYTHON_BIN} ${PLUGIN_DIR}/scripts/setup_config.py"
echo "  2. Restart Google Antigravity (App, IDE, or agy CLI) and invoke:"
echo "     /9router-orchestrator <your task>"
