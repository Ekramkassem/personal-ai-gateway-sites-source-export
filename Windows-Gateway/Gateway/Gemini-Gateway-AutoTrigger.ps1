[CmdletBinding()]
param([switch]$SelfTest)

$ErrorActionPreference = 'Stop'
# Single-flight repair revision 2: persist one active task until its matching response is verified.

$script:workspace = Join-Path $env:USERPROFILE 'Documents\AI-Workspace'
$script:queuePath = Join-Path $script:workspace 'Memory\ProviderExchange\queue-intents'
$script:jobsPath = Join-Path $script:workspace 'RemoteExchange\ProviderExchange\gemini\jobs'
$script:statePath = Join-Path $script:workspace 'Memory\ProviderExchange\gemini-desktop-trigger-state.json'
$script:logPath = Join-Path $script:workspace 'Memory\ProviderExchange\gemini-desktop-trigger.log'
$script:stopPath = Join-Path $script:workspace 'Gateway\Gemini-Gateway-AutoTrigger.stop'

$script:processed = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
$script:activeTaskId = $null
$script:activePhase = $null
$script:activeSinceUtc = $null
$script:lastAttempt = @{}
$script:lastWaitLogUtc = [datetime]::MinValue

function Write-Log([string]$message) {
    try {
        Add-Content -LiteralPath $script:logPath -Value ('{0:u} {1}' -f [datetime]::UtcNow, $message) -Encoding UTF8
    } catch {}
}

function Save-State {
    $payload = [pscustomobject]@{
        schema = 'gemini-desktop-trigger-state-v2'
        processed = @($script:processed | Sort-Object)
        active_task_id = $script:activeTaskId
        active_phase = $script:activePhase
        active_since_utc = $script:activeSinceUtc
    }
    $json = $payload | ConvertTo-Json -Compress -Depth 4
    $tempPath = $script:statePath + '.tmp'
    [System.IO.File]::WriteAllText($tempPath, $json, [System.Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $tempPath -Destination $script:statePath -Force
}

function Baseline-ExistingIntents {
    Get-ChildItem -LiteralPath $script:queuePath -Filter '*.json' -File -ErrorAction SilentlyContinue |
        ForEach-Object {
            if ($_.BaseName -match '^[a-f0-9]{32}$') {
                [void]$script:processed.Add($_.BaseName)
            }
        }
    Save-State
}

function Load-State {
    $script:processed = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $script:activeTaskId = $null
    $script:activePhase = $null
    $script:activeSinceUtc = $null

    if (-not (Test-Path -LiteralPath $script:statePath -PathType Leaf)) {
        Baseline-ExistingIntents
        Write-Log 'First start: existing queue intents baselined; only new tasks will trigger Gemini.'
        return
    }

    try {
        $saved = Get-Content -LiteralPath $script:statePath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
        if ($saved.schema -notin @('gemini-desktop-trigger-state-v1', 'gemini-desktop-trigger-state-v2')) {
            throw 'Invalid state schema'
        }

        foreach ($id in @($saved.processed)) {
            if ($id -is [string] -and $id -match '^[a-f0-9]{32}$') {
                [void]$script:processed.Add($id)
            }
        }

        if ($saved.schema -eq 'gemini-desktop-trigger-state-v2' -and
            $saved.active_task_id -is [string] -and
            $saved.active_task_id -match '^[a-f0-9]{32}$') {
            $script:activeTaskId = $saved.active_task_id
            $script:activePhase = [string]$saved.active_phase
            $script:activeSinceUtc = [string]$saved.active_since_utc
        }

        if ($saved.schema -eq 'gemini-desktop-trigger-state-v1') {
            Save-State
            Write-Log 'Migrated trigger state v1 to v2; preserved all processed task IDs.'
        } elseif ($script:activeTaskId) {
            Write-Log "Recovered active task $script:activeTaskId in phase '$script:activePhase'; waiting for its matching response without re-triggering."
        }
    } catch {
        $script:processed.Clear()
        $script:activeTaskId = $null
        $script:activePhase = $null
        $script:activeSinceUtc = $null
        Baseline-ExistingIntents
        Write-Log 'State was invalid; existing queue intents were safely baselined to prevent replay.'
    }
}

function Get-ValidatedTask([string]$taskId) {
    if ($taskId -notmatch '^[a-f0-9]{32}$') { return $null }

    $intentPath = Join-Path $script:queuePath ($taskId + '.json')
    $taskFolder = Join-Path $script:jobsPath $taskId
    $requestPath = Join-Path $taskFolder 'request.json'
    $responsePath = Join-Path $taskFolder 'response.json'

    if (-not (Test-Path -LiteralPath $intentPath -PathType Leaf)) { return $null }
    if (-not (Test-Path -LiteralPath $requestPath -PathType Leaf)) { return $null }

    try {
        $intent = Get-Content -LiteralPath $intentPath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
        $request = Get-Content -LiteralPath $requestPath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return $null
    }

    if ($intent.schema -ne 'gemini-queue-intent-v1' -or
        $intent.task_id -ne $taskId -or
        $intent.request_sha256 -notmatch '^[a-f0-9]{64}$') {
        return $null
    }

    if ($request.provider -ne 'gemini' -or
        $request.task_id -ne $taskId -or
        $request.request_sha256 -ne $intent.request_sha256) {
        return $null
    }

    return [pscustomobject]@{
        TaskId = $taskId
        RequestSha256 = [string]$request.request_sha256
        TaskFolder = $taskFolder
        ResponsePath = $responsePath
    }
}

function Test-TaskResponseReady([string]$taskId, [string]$requestSha256) {
    $task = Get-ValidatedTask $taskId
    if ($null -eq $task -or $task.RequestSha256 -ne $requestSha256) { return $false }
    if (-not (Test-Path -LiteralPath $task.ResponsePath -PathType Leaf)) { return $false }

    try {
        $response = Get-Content -LiteralPath $task.ResponsePath -Raw -Encoding UTF8 | ConvertFrom-Json -ErrorAction Stop
    } catch {
        return $false
    }

    return (
        $response.schema -eq 'gateway-manual-response-v1' -and
        $response.task_id -eq $taskId -and
        $response.request_sha256 -eq $requestSha256
    )
}

function Complete-ActiveTaskIfReady {
    if (-not $script:activeTaskId) { return $false }

    $task = Get-ValidatedTask $script:activeTaskId
    if ($null -eq $task) { return $false }

    if (Test-TaskResponseReady $task.TaskId $task.RequestSha256) {
        $completedId = $script:activeTaskId
        [void]$script:processed.Add($completedId)
        $script:activeTaskId = $null
        $script:activePhase = $null
        $script:activeSinceUtc = $null
        $script:lastWaitLogUtc = [datetime]::MinValue
        Save-State
        Write-Log "Verified matching response.json for task $completedId; released the single-flight slot."
        return $true
    }

    return $false
}

function Process-Intent([string]$path, [scriptblock]$TriggerAction) {
    if ($script:activeTaskId) { return }

    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return }
    $taskId = [System.IO.Path]::GetFileNameWithoutExtension($path)
    if ($taskId -notmatch '^[a-f0-9]{32}$' -or $script:processed.Contains($taskId)) { return }

    if ($script:lastAttempt.ContainsKey($taskId) -and
        ((Get-Date) - $script:lastAttempt[$taskId]).TotalSeconds -lt 10) {
        return
    }
    $script:lastAttempt[$taskId] = Get-Date

    $task = Get-ValidatedTask $taskId
    if ($null -eq $task) {
        Write-Log "Task $taskId is not fully staged or failed identity checks; it remains pending."
        return
    }

    if (Test-Path -LiteralPath $task.ResponsePath -PathType Leaf) {
        if (Test-TaskResponseReady $task.TaskId $task.RequestSha256) {
            [void]$script:processed.Add($taskId)
            Save-State
            Write-Log "Task $taskId already has a matching response; marked complete without triggering Gemini."
        } else {
            $script:activeTaskId = $taskId
            $script:activePhase = 'response_validation_pending'
            $script:activeSinceUtc = [datetime]::UtcNow.ToString('o')
            Save-State
            Write-Log "Task $taskId has a response file that failed identity/hash validation; holding the queue for manual review."
        }
        return
    }

    $script:activeTaskId = $taskId
    $script:activePhase = 'dispatching'
    $script:activeSinceUtc = [datetime]::UtcNow.ToString('o')
    Save-State

    try {
        $sent = & $TriggerAction $taskId
    } catch {
        $script:activePhase = 'dispatch_uncertain'
        Save-State
        Write-Log "Dispatch outcome for task $taskId is uncertain: $($_.Exception.Message). Keeping the active lock; no automatic retry."
        return
    }

    if ($sent) {
        $script:activePhase = 'awaiting_response'
        Save-State
        Write-Log "Trigger sent for task $taskId; waiting for a matching response.json. No other task will be triggered meanwhile."
    } else {
        $script:activeTaskId = $null
        $script:activePhase = $null
        $script:activeSinceUtc = $null
        Save-State
        Write-Log "AutoTrigger is monitor-only; task $taskId remains pending for the Gateway CUA dispatcher."
    }
}

function Invoke-GeminiExecute([string]$taskId) {
    # Monitor-only compatibility hook. Gemini activation and prompt dispatch
    # are exclusively owned by the Gateway CUA worker. This watcher must never
    # activate the window, send keystrokes, paste text, or submit Enter.
    Write-Log "Task $taskId remains pending for the Gateway CUA dispatcher; AutoTrigger performs no UI input."
    return $false
}

function Assert-SelfTest([bool]$condition, [string]$message) {
    if (-not $condition) { throw "SELFTEST FAIL: $message" }
}

function New-SyntheticTask([string]$taskId, [string]$requestSha256) {
    $taskFolder = Join-Path $script:jobsPath $taskId
    New-Item -ItemType Directory -Path $taskFolder -Force | Out-Null

    $request = [pscustomobject]@{
        provider = 'gemini'
        task_id = $taskId
        request_sha256 = $requestSha256
    }
    $intent = [pscustomobject]@{
        schema = 'gemini-queue-intent-v1'
        task_id = $taskId
        request_sha256 = $requestSha256
    }

    [System.IO.File]::WriteAllText(
        (Join-Path $taskFolder 'request.json'),
        ($request | ConvertTo-Json -Compress -Depth 3),
        [System.Text.UTF8Encoding]::new($false)
    )
    $intentPath = Join-Path $script:queuePath ($taskId + '.json')
    [System.IO.File]::WriteAllText(
        $intentPath,
        ($intent | ConvertTo-Json -Compress -Depth 3),
        [System.Text.UTF8Encoding]::new($false)
    )
    return $intentPath
}

function Write-SyntheticResponse([string]$taskId, [string]$requestSha256, [string]$summary) {
    $taskFolder = Join-Path $script:jobsPath $taskId
    $response = [pscustomobject]@{
        schema = 'gateway-manual-response-v1'
        task_id = $taskId
        request_sha256 = $requestSha256
        summary = $summary
        artifacts = @()
    }
    [System.IO.File]::WriteAllText(
        (Join-Path $taskFolder 'response.json'),
        ($response | ConvertTo-Json -Compress -Depth 3),
        [System.Text.UTF8Encoding]::new($false)
    )
}

function Invoke-AutoTriggerSelfTest {
    $testRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('GeminiAutoTriggerSelfTest-' + [guid]::NewGuid().ToString('N'))
    $script:workspace = $testRoot
    $script:queuePath = Join-Path $testRoot 'Memory\ProviderExchange\queue-intents'
    $script:jobsPath = Join-Path $testRoot 'RemoteExchange\ProviderExchange\gemini\jobs'
    $script:statePath = Join-Path $testRoot 'Memory\ProviderExchange\gemini-desktop-trigger-state.json'
    $script:logPath = Join-Path $testRoot 'Memory\ProviderExchange\gemini-desktop-trigger.log'

    New-Item -ItemType Directory -Path $script:queuePath -Force | Out-Null
    New-Item -ItemType Directory -Path $script:jobsPath -Force | Out-Null

    try {
        $task1 = '11111111111141118111111111111111'
        $task2 = '22222222222242228222222222222222'
        $hash1 = 'a' * 64
        $hash2 = 'b' * 64
        $path1 = New-SyntheticTask $task1 $hash1
        $path2 = New-SyntheticTask $task2 $hash2

        $script:processed = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        $script:activeTaskId = $null
        $script:activePhase = $null
        $script:activeSinceUtc = $null
        $script:lastAttempt = @{}
        $script:lastWaitLogUtc = [datetime]::MinValue
        $script:testTriggerCalls = 0
        $mockTrigger = {
            param($id)
            $script:testTriggerCalls++
            return $true
        }

        Process-Intent $path1 $mockTrigger
        Assert-SelfTest ($script:activeTaskId -eq $task1) 'first task should become active'
        Assert-SelfTest ($script:processed.Count -eq 0) 'dispatch must not mark task complete'
        Assert-SelfTest ($script:testTriggerCalls -eq 1) 'first task should trigger exactly once'

        Process-Intent $path2 $mockTrigger
        Assert-SelfTest ($script:activeTaskId -eq $task1) 'second task must not replace active task'
        Assert-SelfTest ($script:testTriggerCalls -eq 1) 'second task must not trigger while first is active'
        Assert-SelfTest (-not (Complete-ActiveTaskIfReady)) 'missing response must keep the active slot locked'

        Write-SyntheticResponse $task1 $hash1 'wrong-task-id'
        $badResponse = Get-Content -LiteralPath (Join-Path (Join-Path $script:jobsPath $task1) 'response.json') -Raw | ConvertFrom-Json
        $badResponse.task_id = $task2
        [System.IO.File]::WriteAllText(
            (Join-Path (Join-Path $script:jobsPath $task1) 'response.json'),
            ($badResponse | ConvertTo-Json -Compress -Depth 3),
            [System.Text.UTF8Encoding]::new($false)
        )
        Assert-SelfTest (-not (Complete-ActiveTaskIfReady)) 'mismatched response must not release the active slot'

        Write-SyntheticResponse $task1 $hash1 'task-one-complete'
        Assert-SelfTest (Complete-ActiveTaskIfReady) 'matching response should complete the active task'
        Assert-SelfTest ($script:processed.Contains($task1)) 'completed task should be recorded as processed'
        Assert-SelfTest (-not $script:activeTaskId) 'active slot should clear after verified response'

        Process-Intent $path2 $mockTrigger
        Assert-SelfTest ($script:activeTaskId -eq $task2) 'second task should start after first response is verified'
        Assert-SelfTest ($script:testTriggerCalls -eq 2) 'second task should trigger once after release'

        $script:processed = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        $script:activeTaskId = $null
        $script:activePhase = $null
        $script:activeSinceUtc = $null
        Load-State
        Assert-SelfTest ($script:activeTaskId -eq $task2) 'active task must survive watcher restart'
        Process-Intent $path2 $mockTrigger
        Assert-SelfTest ($script:testTriggerCalls -eq 2) 'restart must not re-trigger an active task'

        Write-SyntheticResponse $task2 $hash2 'task-two-complete'
        Assert-SelfTest (Complete-ActiveTaskIfReady) 'second matching response should complete'
        Assert-SelfTest ($script:processed.Contains($task1) -and $script:processed.Contains($task2)) 'both tasks should be recorded complete'
        Assert-SelfTest (-not $script:activeTaskId) 'no active task should remain after both responses'

        Write-Output 'PASS: single-flight lock prevents overlapping triggers'
        Write-Output 'PASS: dispatch does not mark a task complete'
        Write-Output 'PASS: mismatched response does not release the active slot'
        Write-Output 'PASS: matching response releases the active slot'
        Write-Output 'PASS: active task survives watcher restart without duplicate trigger'
    } finally {
        Remove-Item -LiteralPath $testRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($SelfTest) {
    Invoke-AutoTriggerSelfTest
    return
}

if (-not (Test-Path -LiteralPath $script:queuePath -PathType Container)) {
    throw "Gemini queue-intents directory not found: $script:queuePath"
}

$mutex = [System.Threading.Mutex]::new($false, 'Local\GeminiGatewayAutoTrigger')
try { $ownsMutex = $mutex.WaitOne(0) }
catch [System.Threading.AbandonedMutexException] { $ownsMutex = $true }
if (-not $ownsMutex) {
    $mutex.Dispose()
    exit 0
}

Load-State

Write-Log 'Gemini queue watcher v2 is online.'
try {
    while ($true) {
        if (Test-Path -LiteralPath $script:stopPath) {
            Remove-Item -LiteralPath $script:stopPath -Force -ErrorAction SilentlyContinue
            Write-Log 'Stop file detected; watcher exiting.'
            break
        }

        if ($script:activeTaskId) {
            if (Complete-ActiveTaskIfReady) { continue }

            if ($script:activeSinceUtc) {
                try { $activeAge = ([datetime]::UtcNow - [datetime]::Parse($script:activeSinceUtc)).TotalMinutes }
                catch { $activeAge = 0 }
                if ($activeAge -ge 5 -and (([datetime]::UtcNow - $script:lastWaitLogUtc).TotalMinutes -ge 5)) {
                    Write-Log "Task $script:activeTaskId is still awaiting its matching response after $([math]::Floor($activeAge)) minutes; no new trigger will be sent."
                    $script:lastWaitLogUtc = [datetime]::UtcNow
                }
            }

            Start-Sleep -Milliseconds 800
            continue
        }

        $files = Get-ChildItem -LiteralPath $script:queuePath -Filter '*.json' -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTimeUtc
        foreach ($file in $files) {
            if (-not $script:processed.Contains($file.BaseName)) {
                Process-Intent $file.FullName { param($id) Invoke-GeminiExecute $id }
                if ($script:activeTaskId) { break }
            }
        }

        Start-Sleep -Milliseconds 800
    }
} finally {
    try { $mutex.ReleaseMutex() } catch {}
    $mutex.Dispose()
}
