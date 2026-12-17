"""Offline baseline security gate for gateway code, not the trading project."""
import json, os, shutil, subprocess, tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent
WORKSPACE = ROOT.parent
TOOLKIT = Path(os.environ["LOCALAPPDATA"]) / "BRAIN-MCP" / "toolkit"
GITLEAKS=Path(r"C:\Users\YOSIF\AppData\Local\Microsoft\WinGet\Packages\Gitleaks.Gitleaks_Microsoft.Winget.Source_8wekyb3d8bbwe\gitleaks.exe")
SEMGREP=TOOLKIT/"python/Scripts/semgrep.exe"
FILES=("gateway.py","gateway_v2.py","workflow.py","security_check.py","workflow_test.py","local_tasks.py","local_tasks_test.py","computer_use.py","gateway_v3.py","process_guard.py","maintenance.py","maintenance_test.py","semantic_smoke.py","plan_engine.py","plan_engine_test.py","gateway_v4.py","semantic_memory.py","semantic_memory_test.py","gateway_v5.py","plan_scheduler.py","plan_scheduler_test.py","gateway_v6.py","desktop_actions.py","gateway_v7.py","quiet_launcher.py","coordination.py","coordination_test.py","gateway_v8.py","window_sequence.py","window_sequence_test.py","browser_gateway.py","model_router.py","model_router_test.py","browser_process_guard.py","browser_session.cjs","browser_session_test.cjs","agent_loop.py","agent_loop_test.py","gateway_v9.py","dispatch_journal.py","dispatch_journal_test.py","gateway_v10.py","dispatch_connector_proof.py","brain_gateway_pilot.py","completion_notify.py","completion_notify_test.py","completion_notify_verify.py","completion_notify_real_test.py","notify_credential.py","gateway_v11.py","reservation_lifecycle.py","reservation_lifecycle_test.py","gateway_v12.py","reservation_lifecycle_verify.py","reservation_bridge.py","dashboard.py","dashboard_test.py","gateway_v13.py","dashboard_verify.py","codex_usage.py","codex_usage_test.py","gateway_v14.py","codex_usage_verify.py","codex_account_usage.py","thread_dashboard.py","thread_dashboard_test.py","thread_dashboard_verify.py","native_console.py","native_turn.py","native_console_web.py","native_console_test.py","native_console_verify.py","thread_sync.py","thread_sync_test.py","ui_theme.py","ui_theme_test.py","desktop_build_verify.py","desktop_ui_verify.py","supervisor_sync.py","supervisor_sync_test.py","t3_catalog.py","t3_catalog_test.py","native_turn_test.py","desktop_language_verify.py","desktop_native_release_verify.py","desktop_time_review_verify.py","desktop_astra_review_verify.py","desktop_final_candidate_verify.py","native_console_client_test.cjs","desktop_startup_health_verify.py","desktop_commander_verify.py","commander_remote.py","reliable_execution.py","reliable_execution_test.py","reliable_execution_verify.py")
RULES={"rules":[
 {"id":"gateway-shell-true","languages":["python"],"severity":"ERROR","message":"Do not invoke a shell in the gateway.","pattern":"subprocess.run(..., shell=True, ...)"},
 {"id":"gateway-dynamic-eval","languages":["python"],"severity":"ERROR","message":"Do not evaluate dynamic Python.","pattern-either":[{"pattern":"eval(...)"},{"pattern":"exec(...)"}]},
 {"id":"gateway-js-dynamic-eval","languages":["javascript"],"severity":"ERROR","message":"No dynamic JavaScript evaluation.","pattern-either":[{"pattern":"eval(...)"},{"pattern":"new Function(...)"}]},
 {"id":"gateway-js-shell-exec","languages":["javascript"],"severity":"ERROR","message":"No shell execution in browser worker.","pattern-either":[{"pattern":"require('node:child_process').exec(...)"},{"pattern":"require('node:child_process').execSync(...)"},{"pattern":"require('child_process').exec(...)"},{"pattern":"require('child_process').execSync(...)"}]}
]}
def call(argv,cwd):
    # Local rules only; no account or telemetry. Never return raw findings.
    env={k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT","WINDIR","SYSTEMDRIVE","PATH","PATHEXT","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","HOMEDRIVE","HOMEPATH","COMSPEC"}}
    env.update({"SEMGREP_SEND_METRICS":"off","SEMGREP_ENABLE_VERSION_CHECK":"0"})
    p=subprocess.run([str(a) for a in argv],cwd=cwd,env=env,stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding="utf-8",errors="replace",timeout=45,shell=False)
    return p.returncode,p.stdout
def scan():
    with tempfile.TemporaryDirectory(prefix="brain-gate-") as tmp:
        base=Path(tmp)
        src=base/"src"
        src.mkdir()
        for name in FILES:
            shutil.copyfile(ROOT/name,src/name)
        config=base/"rules.json"
        config.write_text(json.dumps(RULES),encoding="utf-8")
        # First prove local rules detect a deliberately unsafe, non-executed fixture.
        fixture=base/"positive.py"
        fixture.write_text("import subprocess\nsubprocess.run(['not-executed'], shell=True)\n",encoding="utf-8")
        js_fixture=base/"positive.cjs"
        js_fixture.write_text("eval('not-executed');\n",encoding="utf-8")
        common=[SEMGREP,"scan","--config",config,"--metrics=off","--disable-version-check","--json","--error","--no-git-ignore"]
        code,output=call([*common,fixture],base)
        try:
            detected=code==1 and any(r.get("check_id","").endswith("gateway-shell-true") for r in json.loads(output).get("results",[]))
        except ValueError:
            detected=False
        js_code,js_output=call([*common,js_fixture],base)
        try:
            js_detected=js_code==1 and any(r.get("check_id","").endswith("gateway-js-dynamic-eval") for r in json.loads(js_output).get("results",[]))
        except ValueError:
            js_detected=False
        code,output=call([*common,src],base)
        try:
            report=json.loads(output)
            findings=len(report.get("results",[]))
            errors=len(report.get("errors",[]))
            scanned=len(report.get("paths",{}).get("scanned",[]))
        except ValueError:
            findings=errors=scanned=-1
        secret_exit,_=call([GITLEAKS,"dir",src,"--redact=100","--no-banner","--no-color","--timeout","20","--exit-code","1"],base)
        return {"semgrep_positive_control":detected,"javascript_positive_control":js_detected,"semgrep_exit":code,"findings":findings,"errors":errors,"scanned_files":scanned,
                "gitleaks_exit":secret_exit,"passed":detected and js_detected and code==0 and findings==0 and errors==0 and scanned==len(FILES) and secret_exit==0,
                "scope":"gateway source only; not a comprehensive security audit"}
if __name__=="__main__":
    result=scan()
    print(json.dumps(result))
    raise SystemExit(0 if result["passed"] else 1)
