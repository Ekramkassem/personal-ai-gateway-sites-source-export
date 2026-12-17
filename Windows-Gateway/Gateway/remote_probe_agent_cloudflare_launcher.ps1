$ErrorActionPreference = 'Stop'

$env:GATEWAY_REMOTE_PROBE_BASE = 'https://personal-ai-gateway.sharmayoussef.workers.dev/api/v1'

$python = Join-Path $env:APPDATA 'uv\tools\mcp-server-motherduck\Scripts\pythonw.exe'
$agent = Join-Path $env:USERPROFILE 'Documents\AI-Workspace\Gateway\remote_probe_agent_v8_gemini_candidate.py'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Gateway Python runtime is missing.'
}
if (-not (Test-Path -LiteralPath $agent -PathType Leaf)) {
    throw 'Gateway Remote Probe agent is missing.'
}

& $python $agent
exit $LASTEXITCODE
