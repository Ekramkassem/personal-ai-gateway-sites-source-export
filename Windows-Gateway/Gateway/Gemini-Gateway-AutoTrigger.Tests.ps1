$ErrorActionPreference = 'Stop'

$watcherPath = Join-Path $PSScriptRoot 'Gemini-Gateway-AutoTrigger.ps1'
if (-not (Test-Path -LiteralPath $watcherPath -PathType Leaf)) {
    throw "Watcher not found: $watcherPath"
}

$source = [System.IO.File]::ReadAllText($watcherPath)
$checks = @(
    [pscustomobject]@{ Name = 'persistent active-task lock'; Passed = $source.Contains('$script:activeTaskId') },
    [pscustomobject]@{ Name = 'response receipt validation'; Passed = $source.Contains('gateway-manual-response-v1') },
    [pscustomobject]@{ Name = 'atomic command plus Enter'; Passed = $source.Contains('$script:shell.SendKeys(''GATEWAY_EXECUTE{ENTER}'')') },
    [pscustomobject]@{ Name = 'no split Enter keystroke'; Passed = -not $source.Contains('$script:shell.SendKeys(''{ENTER}'')') },
    [pscustomobject]@{ Name = 'no Answer now automation'; Passed = -not $source.Contains('Answer now') }
)

$failed = @($checks | Where-Object { -not $_.Passed })
foreach ($check in $checks) {
    if ($check.Passed) { Write-Output "PASS: $($check.Name)" }
    else { Write-Output "FAIL: $($check.Name)" }
}
if ($failed.Count -gt 0) {
    throw "Regression checks failed: $($failed.Name -join ', ')"
}

& $watcherPath -SelfTest
Write-Output 'PASS: Gemini AutoTrigger regression suite'
