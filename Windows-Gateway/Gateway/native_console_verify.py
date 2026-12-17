"""Limited-user offline native console verification."""
import hashlib,json,subprocess,sys
from datetime import datetime,timezone
from pathlib import Path
import codex_usage as u
import native_console as n
ROOT=u.ROOT;HERE=ROOT/"Gateway";PY=Path(sys.executable).with_name("python.exe")
FILES=("native_console.py","native_turn.py","native_console_web.py","native_console_test.py","native_console_verify.py","dashboard.py","local_tasks.py","security_check.py")
def run(name):
    p=subprocess.run([str(PY),str(HERE/name)],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=75)
    return {"exit":p.returncode,"stdout":p.stdout.decode(errors="replace")[-4000:],"stderr":p.stderr.decode(errors="replace")[-5000:]}
def main():
    u.guard()
    r={"ok":False,"utc":datetime.now(timezone.utc).isoformat(),"admin":False,"model_requests":0,"external_network":False}
    try:
        r["hashes"]={f:hashlib.sha256((HERE/f).read_bytes()).hexdigest() for f in FILES}
        r["tests"]=run("native_console_test.py");assert r["tests"]["exit"]==0
        r["security"]=run("security_check.py");assert r["security"]["exit"]==0
        assert not n.live_gate()
        r["live_gate_closed"]=True
        r["hashes_unchanged"]=r["hashes"]=={f:hashlib.sha256((HERE/f).read_bytes()).hexdigest() for f in FILES}
        assert r["hashes_unchanged"]
        r["ok"]=True
    except Exception as e:r["error"]=type(e).__name__
    finally:
        r["finished_utc"]=datetime.now(timezone.utc).isoformat()
        out=ROOT/"Logs/native-console-verify.json";temp=out.with_suffix(".tmp")
        temp.write_text(json.dumps(r,indent=2),encoding="utf-8");temp.replace(out)
    return 0 if r["ok"] else 1
if __name__=="__main__":
    u.guard()
    if sys.argv[1:]==["--worker"]:raise SystemExit(main())
    if sys.argv[1:]:raise SystemExit(2)
    p=subprocess.run([str(PY),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=180)
    raise SystemExit(p.returncode)
