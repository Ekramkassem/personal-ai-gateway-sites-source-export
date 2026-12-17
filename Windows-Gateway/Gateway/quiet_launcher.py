"""Console-free launcher for the existing fixed, limited-user workspace tasks."""
import ctypes, json, os, subprocess, sys, time
from ctypes import wintypes
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
OPS=frozenset(("probe","semantic_setup","semantic_smoke","desktop_smoke","plan_verify","release_verify","release_checkpoint","memory_verify","desktop_actions_verify","maintenance"))
def main(op):
    if op not in OPS:raise ValueError("Unknown fixed task")
    sid=wintypes.DWORD()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0 or ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError("Limited interactive user required")
    if op=="maintenance":
        exe=Path(os.environ["APPDATA"])/"uv/tools/mcp-server-motherduck/Scripts/python.exe"
        args=[str(exe),str(ROOT/"Gateway/maintenance.py"),"--tick"]
    else:
        args=[r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe","-NoProfile","-NonInteractive","-File",str(ROOT/"Gateway/user_bridge.ps1"),"-Operation",op]
    start=time.perf_counter()
    result={"operation":op,"session":sid.value,"admin":False,"launcher_console_visible":False,"creation_mode":"CREATE_NO_WINDOW"}
    hwnd=ctypes.windll.kernel32.GetConsoleWindow()
    if hwnd:result["launcher_console_visible"]=bool(ctypes.windll.user32.IsWindowVisible(hwnd))
    try:
        p=subprocess.run(args,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW,shell=False,timeout=550)
        result["exit"]=p.returncode
        return p.returncode
    except Exception as e:
        result["exit"]=1;result["error"]=type(e).__name__
        return 1
    finally:
        result["elapsed_seconds"]=round(time.perf_counter()-start,3)
        report=ROOT/"Logs"/("quiet-launch-"+op+".json")
        temp=report.with_suffix(".tmp")
        temp.write_text(json.dumps(result),encoding="utf-8");temp.replace(report)
if __name__=="__main__":
    raise SystemExit(main(sys.argv[1]) if len(sys.argv)==2 else 2)
