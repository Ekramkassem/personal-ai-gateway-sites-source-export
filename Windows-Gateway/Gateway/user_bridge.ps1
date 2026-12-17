param([Parameter(Mandatory=$true)][ValidateSet('probe','semantic_setup','semantic_smoke','desktop_smoke','plan_verify','release_verify','release_checkpoint','memory_verify','desktop_actions_verify')][string]$Operation)
$ErrorActionPreference='Stop'
$workspace=Split-Path -Parent $PSScriptRoot
$owner='YOSIF'
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
$principal=New-Object Security.Principal.WindowsPrincipal($identity)
$admin=$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$session=(Get-Process -Id $PID).SessionId
$report=Join-Path $workspace ("Logs\user-bridge-"+$Operation+".json")
$result=[ordered]@{operation=$Operation;utc=[DateTime]::UtcNow.ToString('o');user=$env:USERNAME;session=$session;admin=$admin;ok=$false}
try {
    if ($env:USERNAME -ne $owner -or $admin -or $session -eq 0) {throw 'Expected limited interactive owner session'}
    $py=Join-Path $env:APPDATA 'uv\tools\mcp-server-motherduck\Scripts\python.exe'
    if (!(Test-Path -LiteralPath $py)) {throw 'Missing gateway runtime'}
    if ($Operation -eq 'probe') {
        $result['python']=(& $py --version | Out-String).Trim()
        if ($LASTEXITCODE -ne 0) {throw 'Python probe failed'}
        $result['free_gib']=[math]::Round((Get-PSDrive C).Free/1GB,2)
        $result['gateway_exists']=Test-Path (Join-Path $workspace 'Gateway\gateway_v3.py')
    } elseif ($Operation -eq 'desktop_actions_verify') {
        $ui=Join-Path $env:LOCALAPPDATA 'BRAIN-MCP\toolkit\python\Scripts\python.exe'
        $output=& $ui (Join-Path $workspace 'Gateway\desktop_actions.py') --self-test
        $code=$LASTEXITCODE
        $result['desktop_actions']=$output|ConvertFrom-Json
        if($code -ne 0 -or !$result.desktop_actions.passed){throw 'Desktop action verification failed'}
    } elseif ($Operation -eq 'memory_verify') {
        $os=Get-CimInstance Win32_OperatingSystem
        if($os.FreePhysicalMemory -lt 1536*1024){throw 'Resource floor: 1.5 GiB free RAM required'}
        & $py (Join-Path $workspace 'Gateway\semantic_memory_test.py')
        if($LASTEXITCODE -ne 0){throw 'Semantic policy tests failed'}
        $output=& $py (Join-Path $workspace 'Gateway\gateway_v5.py') --self-test
        if($LASTEXITCODE -ne 0){throw 'Semantic integration failed'}
        $result['memory']=$output|ConvertFrom-Json
        if(!$result.memory.passed){throw 'Memory assertion failed'}
    } elseif ($Operation -eq 'release_checkpoint') {
        # One-time verified v0.10 checkpoint; exact receipt, baseline and file set.
        $git=Join-Path $env:LOCALAPPDATA 'MinGit\cmd\git.exe'
        $expectedHead='c578fac4a8aed7cb94bee43c6951ff40864bbda0'
        $receipt=Get-Content (Join-Path $workspace 'Logs\user-bridge-release_verify.json') -Raw|ConvertFrom-Json
        if($receipt.utc -ne '2026-12-12T16:56:02.4098830Z' -or !$receipt.ok -or $receipt.admin -or $receipt.session -ne 1 -or $receipt.head -ne $expectedHead -or !$receipt.candidate_hashes_unchanged -or !$receipt.security.passed -or $receipt.security.scanned_files -ne 44 -or !$receipt.security.javascript_positive_control -or !$receipt.scheduler.passed -or !$receipt.desktop.passed -or !$receipt.desktop.artifact_bridge_verified -or !$receipt.desktop.desktop.sequence.passed -or !$receipt.coordination.integration.browser_live_verified -or !$receipt.coordination.integration.model_route_verified -or $receipt.coordination.integration.tools -ne 46 -or !$receipt.coordination.process_guard.ok -or $receipt.coordination.process_guard.remaining_processes -ne 0 -or !$receipt.coordination.agent_cycle_integration.passed -or $receipt.coordination.agent_cycle_integration.tools -ne 50 -or !$receipt.coordination.agent_cycle_integration.idempotent_start -or !$receipt.coordination.agent_cycle_integration.terminal_replay_unchanged -or !$receipt.coordination.dispatch_integration.passed -or $receipt.coordination.dispatch_integration.tools -ne 56 -or !$receipt.connector_proof_verified -or !$receipt.brain_pilot_verified -or $receipt.passed_test_files.Count -ne 7){throw 'Required verification receipt missing'}
        $head=(& $git -C $workspace rev-parse HEAD|Out-String).Trim()
        if($LASTEXITCODE -ne 0 -or $head -ne $expectedHead){throw 'Unexpected checkpoint baseline'}
        $staged=@(& $git -C $workspace diff --cached --name-only)
        if($LASTEXITCODE -ne 0 -or $staged.Count){throw 'Unexpected staged files'}
        $files=@('Gateway/coordination_test.py','Gateway/local_tasks.py','Gateway/security_check.py','README.md','Gateway/dispatch_journal.py','Gateway/dispatch_journal_test.py','Gateway/gateway_v10.py','Gateway/dispatch_connector_proof.py','Gateway/brain_gateway_pilot.py','Gateway/user_bridge.ps1','Config/workspace.json')
        $modified=@(& $git -C $workspace diff --name-only)
        if($LASTEXITCODE -ne 0){throw 'Git diff failed'}
        $untracked=@(& $git -C $workspace ls-files --others --exclude-standard)
        if($LASTEXITCODE -ne 0){throw 'Git untracked listing failed'}
        if(@(Compare-Object ($files|Sort-Object) (@($modified+$untracked)|Sort-Object)).Count){throw 'Unexpected changed files; stop'}
        $verifiedHashes=@{
            'Gateway/coordination_test.py'='368C1EBC70FE5434F73C29B276F37184A49642CE9A147CE2FEE50257D2DF7C82'
            'Gateway/local_tasks.py'='96EC10043B684796CEB2EF505239FC0B1793E9185A02E37CCC96A41853B96DFC'
            'Gateway/security_check.py'='39D0D0EE8321C04D330D5404F34113D4EC1DFFD4F299879710DAC39BE7FE6FF7'
            'README.md'='C1AC8D20A7EEF2FA00792EF1F3F26B040B587E2000A84A47200BBFD41647A4BC'
            'Gateway/dispatch_journal.py'='5AD9F7646260122017A341D6FC28E5BF98E1F80542812DAE72420EA31F76AA2B'
            'Gateway/dispatch_journal_test.py'='279041A5FF421633B20F5DC5F6922CB47CB174F72803ECEC6567ACF290089926'
            'Gateway/gateway_v10.py'='907CAF5C13130C0E596A083086835FF8DB17C57A63EA830787F4E6C3581D7972'
            'Gateway/dispatch_connector_proof.py'='589051EE2E6030861C6A9328F915A0074A36924BD93EE974C10E006A770DBD31'
            'Gateway/brain_gateway_pilot.py'='703162FB1A8AA67F16773F2901C824F5B0AE52672F8FE059ABE44E15D9B3FEBA'
            'Config/workspace.json'='9124CE5E8209835CB7C8EA09FC199BA3B39057D326702C19B401DC7E11617ED4'
        }
        foreach($f in $verifiedHashes.Keys){
            if((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $workspace $f)).Hash -ne $verifiedHashes[$f]){throw ('Verified file changed: '+$f)}
        }
        $cfg=Get-Content (Join-Path $workspace 'Config\workspace.json') -Raw|ConvertFrom-Json
        if($cfg.canonical -ne 'Gateway/gateway_v10.py'){throw 'Canonical config mismatch'}
        $null=& $git -C $workspace add -- @files
        if($LASTEXITCODE -ne 0){throw 'Git add failed'}
        $result['diff_check']=@(& $git -C $workspace diff --cached --check)
        if($LASTEXITCODE -ne 0){throw 'Staged diff check failed'}
        $result['commit_output']=@(& $git -C $workspace -c user.name='BRAIN Toolkit' -c user.email='toolkit@local.invalid' commit -m 'Release v0.10 connector journal and BRAIN pilot')
        if($LASTEXITCODE -ne 0){throw 'Local commit failed'}
        $result['head']=(& $git -C $workspace rev-parse HEAD|Out-String).Trim()
        $result['status']=@(& $git -C $workspace status --short)
        $result['remotes']=@(& $git -C $workspace remote)
        if($LASTEXITCODE -ne 0 -or $result.status.Count -or $result.remotes.Count){throw 'Post-commit verification failed'}
    } elseif ($Operation -eq 'release_verify') {
        $os=Get-CimInstance Win32_OperatingSystem
        if($os.FreePhysicalMemory -lt 1024*1024){throw 'Resource floor: 1 GiB free RAM required'}
        $candidateFiles=@('Gateway/coordination_test.py','Gateway/local_tasks.py','Gateway/security_check.py','README.md','Gateway/dispatch_journal.py','Gateway/dispatch_journal_test.py','Gateway/gateway_v10.py','Gateway/dispatch_connector_proof.py','Gateway/brain_gateway_pilot.py','Gateway/user_bridge.ps1')
        $result['candidate_hashes']=[ordered]@{}
        foreach($f in $candidateFiles){$result.candidate_hashes[$f]=(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $workspace $f)).Hash}
        $tests=@('workflow_test.py','local_tasks_test.py','maintenance_test.py','plan_engine_test.py','semantic_memory_test.py','plan_scheduler_test.py','coordination_test.py')
        $result['test_results']=[ordered]@{}
        foreach($test in $tests){
            $savedPreference=$ErrorActionPreference
            try {
                $ErrorActionPreference='Continue'
                $testOutput=@(& $py (Join-Path $workspace ('Gateway\'+$test)) 2>&1 | ForEach-Object {$_.ToString()})
                $testExit=$LASTEXITCODE
            } finally { $ErrorActionPreference=$savedPreference }
            $result.test_results[$test]=@{exit=$testExit;tail=@($testOutput|Select-Object -Last 30)}
            if($test -eq 'coordination_test.py' -and (Test-Path -LiteralPath (Join-Path $workspace 'Logs\coordination-test.json'))){$result['coordination']=Get-Content (Join-Path $workspace 'Logs\coordination-test.json') -Raw|ConvertFrom-Json}
            if($testExit -ne 0){throw ('Test failed: '+$test)}
        }
        $scan=& $py (Join-Path $workspace 'Gateway\security_check.py')
        if($LASTEXITCODE -ne 0){throw 'Security gate failed'}
        $result['security']=$scan|ConvertFrom-Json
        if(!$result.security.passed){throw 'Security assertion failed'}
        $git=Join-Path $env:LOCALAPPDATA 'MinGit\cmd\git.exe'
        if(!(Test-Path $git)){throw 'Git unavailable'}
        $result['head']=(& $git -C $workspace rev-parse HEAD|Out-String).Trim()
        if($LASTEXITCODE -ne 0){throw 'Git HEAD failed'}
        $result['status']=@(& $git -C $workspace status --short)
        if($LASTEXITCODE -ne 0){throw 'Git status failed'}
        $result['diff_check']=@(& $git -C $workspace diff --check)
        if($LASTEXITCODE -ne 0){throw 'Git diff check failed'}
        $result['passed_test_files']=$tests
        $result['coordination']=Get-Content (Join-Path $workspace 'Logs\coordination-test.json') -Raw|ConvertFrom-Json
        if(!$result.coordination.passed -or $result.coordination.tests -ne 10 -or !$result.coordination.integration.passed -or $result.coordination.integration.tools -ne 46 -or !$result.coordination.integration.model_route_verified -or !$result.coordination.integration.browser_live_verified){throw 'Coordination or browser integration not verified'}
        if(!$result.coordination.agent_cycle_integration.passed -or $result.coordination.agent_cycle_integration.tools -ne 50 -or !$result.coordination.agent_cycle_integration.idempotent_start -or !$result.coordination.agent_cycle_integration.terminal_replay_unchanged){throw 'Agent cycle integration not verified'}
        if(!$result.coordination.dispatch_integration.passed -or $result.coordination.dispatch_integration.tools -ne 56 -or !$result.coordination.dispatch_integration.idempotent_prepare -or !$result.coordination.dispatch_integration.cancelled_launch_denied -or $result.coordination.dispatch_integration.external_calls){throw 'Dispatch journal integration not verified'}
        $proofPath=Join-Path $workspace 'Logs\dispatch-proof-local-receipt.json'
        $evidencePath=Join-Path $workspace 'Logs\dispatch-proof-t3-evidence.json'
        if((Get-FileHash $proofPath -Algorithm SHA256).Hash -ne '1B87EB8FDBFCC507ECF6F61F4C5B82ABF270F0A01CB68B86A28675A65F1B091B' -or (Get-FileHash $evidencePath -Algorithm SHA256).Hash -ne '91D91AE69FBE5AB2DE37BD2A1F3A64A80316F1A78C1AB870C07B518CDE2D8506'){throw 'Connector proof evidence changed'}
        $proof=Get-Content $proofPath -Raw|ConvertFrom-Json
        $evidence=Get-Content $evidencePath -Raw|ConvertFrom-Json
        if(!$proof.ok -or $proof.admin -or $proof.session -ne 1 -or $proof.journal.state -ne 'needs_review' -or $proof.journal.thread_id -ne $evidence.threadId -or $proof.journal.run_id -ne $evidence.runId -or $evidence.executedModel -ne 'gpt-6-luna' -or $evidence.runCount -ne 1 -or $evidence.status -ne 'completed' -or $null -ne $evidence.activeRunId -or $null -ne $proof.journal.receipt.result){throw 'Actual connector rejection proof missing'}
        $result['connector_proof_verified']=$true
        $pilot=Get-Content (Join-Path $workspace 'Logs\brain-gateway-pilot-receipt.json') -Raw|ConvertFrom-Json
        if(!$pilot.ok -or $pilot.admin -or $pilot.session -ne 1 -or $pilot.request_id -ne 'ce6603d36b5c4d7f820adbfcc4f0bfb1' -or $pilot.result.inspection.state -ne 'completed' -or $pilot.result.inspection.next_step -ne 4 -or $pilot.result.brain_files_changed -or $pilot.result.model_launched){throw 'BRAIN pilot preflight not verified'}
        $result['brain_pilot_verified']=$true
        $output=& $py (Join-Path $workspace 'Gateway\gateway_v6.py') --self-test
        if($LASTEXITCODE -ne 0){throw 'Scheduler integration failed'}
        $result['scheduler']=$output|ConvertFrom-Json
        if(!$result.scheduler.passed){throw 'Scheduler assertion failed'}
        $savedPreference=$ErrorActionPreference
        try {
            $ErrorActionPreference='Continue'
            $output=@(& $py (Join-Path $workspace 'Gateway\gateway_v7.py') --self-test 2>&1 | ForEach-Object {$_.ToString()})
            $desktopExit=$LASTEXITCODE
        } finally {$ErrorActionPreference=$savedPreference}
        if($desktopExit -ne 0){
            $result['desktop_failure_tail']=@($output|Select-Object -Last 25)
            throw 'Desktop MCP integration failed'
        }
        $result['desktop']=($output|Select-Object -Last 1)|ConvertFrom-Json
        if(!$result.desktop.passed -or !$result.desktop.desktop.sequence.passed){throw 'Desktop or sequence assertion failed'}
        if(!$result.coordination.process_guard.ok -or $result.coordination.process_guard.remaining_processes -ne 0){throw 'Browser process guard not verified'}
        foreach($f in $candidateFiles){if((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $workspace $f)).Hash -ne $result.candidate_hashes[$f]){throw ('Source changed during verification: '+$f)}}
        $result['candidate_hashes_unchanged']=$true
    } elseif ($Operation -eq 'plan_verify') {
        & $py (Join-Path $workspace 'Gateway\plan_engine_test.py')
        if ($LASTEXITCODE -ne 0) {throw 'Plan regression failed'}
        $output=& $py (Join-Path $workspace 'Gateway\gateway_v4.py') --self-test
        if ($LASTEXITCODE -ne 0) {throw 'Plan integration failed'}
        $result['plan']=$output | ConvertFrom-Json
        if (!$result.plan.passed) {throw 'Plan assertion failed'}
    } elseif ($Operation -eq 'desktop_smoke') {
        $ui=Join-Path $env:LOCALAPPDATA 'BRAIN-MCP\toolkit\python\Scripts\python.exe'
        $output=& $ui (Join-Path $workspace 'Gateway\computer_use.py')
        if ($LASTEXITCODE -ne 0) {throw 'Desktop smoke failed'}
        $result['desktop']=$output | ConvertFrom-Json
        if (!$result.desktop.passed) {throw 'Desktop assertion failed'}
    } elseif ($Operation -eq 'semantic_smoke') {
        $sem=Join-Path $env:LOCALAPPDATA 'BRAIN-MCP\toolkit\semantic\Scripts\python.exe'
        $output=& $sem (Join-Path $workspace 'Gateway\semantic_smoke.py')
        if ($LASTEXITCODE -ne 0) {throw 'Embedding check failed'}
        $result['semantic_smoke']=$output | ConvertFrom-Json
    } elseif ($Operation -eq 'semantic_setup') {
        if ((Get-PSDrive C).Free -lt 5GB) {throw 'Insufficient free space'}
        $uv=Join-Path $env:USERPROFILE '.local\bin\uv.exe'
        $venv=Join-Path $env:LOCALAPPDATA 'BRAIN-MCP\toolkit\semantic'
        $sem=Join-Path $venv 'Scripts\python.exe'
        if (!(Test-Path -LiteralPath $uv)) {throw 'Missing uv'}
        if (!(Test-Path -LiteralPath $sem)) {
            & $uv venv $venv --python 3.12
            if ($LASTEXITCODE -ne 0) {throw 'Venv failed'}
        }
        & $uv pip install --python $sem fastembed
        if ($LASTEXITCODE -ne 0) {throw 'Install failed'}
        $check=@'
import json
from importlib.metadata import version
from fastembed import TextEmbedding
models=[m for m in TextEmbedding.list_supported_models() if m["model"]=="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"]
print(json.dumps({"version":version("fastembed"),"model_available":bool(models),"models":models},default=str))
'@
        $output=$check | & $sem -
        if ($LASTEXITCODE -ne 0) {throw 'FastEmbed import failed'}
        $result['semantic']=$output | ConvertFrom-Json
    }
    $result.ok=$true
} catch {
    $result['error']=$_.Exception.GetType().Name
    $result['message']=$_.Exception.Message
} finally {
    $tmp=$report+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
    $result|ConvertTo-Json -Depth 8|Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $report -Force
}
if (!$result.ok) {exit 1}
