$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PluginDir = Join-Path $HOME ".gemini\config\plugins\9router-orchestrator"

$PythonCmd = Get-Command python3 -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    $PythonCmd = Get-Command python -ErrorAction SilentlyContinue
}
if (-not $PythonCmd) {
    Write-Error "Python 3.10+ was not found in PATH."
    exit 1
}
$PythonBin = $PythonCmd.Source

Write-Host "[INFO] Installing 9router-orchestrator plugin to $PluginDir"
New-Item -ItemType Directory -Force -Path (Join-Path $PluginDir "scripts") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $PluginDir "skills\9router-orchestrator") | Out-Null

Copy-Item (Join-Path $ScriptDir "plugin.json") (Join-Path $PluginDir "plugin.json") -Force
Copy-Item (Join-Path $ScriptDir "README.md") (Join-Path $PluginDir "README.md") -Force
Copy-Item (Join-Path $ScriptDir "scripts\ninerouter_mcp.py") (Join-Path $PluginDir "scripts\ninerouter_mcp.py") -Force
Copy-Item (Join-Path $ScriptDir "scripts\setup_config.py") (Join-Path $PluginDir "scripts\setup_config.py") -Force
Copy-Item (Join-Path $ScriptDir "skills\9router-orchestrator\SKILL.md") (Join-Path $PluginDir "skills\9router-orchestrator\SKILL.md") -Force

$McpScript = Join-Path $PluginDir "scripts\ninerouter_mcp.py"
$McpConfig = @{
    mcpServers = @{
        ninerouter = @{
            command = $PythonBin
            args = @($McpScript)
        }
    }
} | ConvertTo-Json -Depth 5

Set-Content -Path (Join-Path $PluginDir "mcp_config.json") -Value $McpConfig -Encoding UTF8

Write-Host "[OK] Plugin installed at $PluginDir"
Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Configure your local 9Router API key and models:"
Write-Host "     `"$PythonBin`" `"$PluginDir\scripts\setup_config.py`""
Write-Host "  2. Restart Google Antigravity and run /9router-orchestrator <your task>"
