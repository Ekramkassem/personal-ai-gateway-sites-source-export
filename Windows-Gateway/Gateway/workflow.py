"""Local-only BRAIN workflow helpers. No generic execution or model calls."""
import os, re, json, shutil, subprocess, sqlite3, time, ctypes, uuid
from pathlib import Path
from datetime import datetime, timezone
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parent
TOOLKIT = Path(os.environ["LOCALAPPDATA"]) / "BRAIN-MCP" / "toolkit"
PROJECT = Path(r"C:\Users\YOSIF\Documents\ChatGPT\NT8 scalping brain\Brain-Studio-Recovery")
GIT = Path(r"C:\Users\YOSIF\AppData\Local\MinGit\cmd\git.exe")
NODE = Path(r"C:\Program Files\nodejs\node.exe")
DB = WORKSPACE / "Memory" / "workflow.sqlite3"
PROFILES = {
    "cvd": ["--test", "--test-isolation=none", "test/deep-effort-cvd-settings.test.cjs", "test/deep-effort-cvd-bounded.test.cjs"],
    "router_mock": ["--test", "--test-isolation=none", "--test-name-pattern=ModelRouter enforces|Agent runtime performs", "research/test/runtimes-router.test.cjs"],
}
# Reviewed baseline; new commits require review before expanding executable profiles.
REVIEWED_HEAD = "d2ceca619a2152c18528601a3449faf427b892e9"
EXPECTED = {"cvd": 3, "router_mock": 2}
ROUTES = {
    "inspect": "Local Serena and Git read-only tools",
    "test": "Local deterministic Node tests",
    "data": "Local DuckDB; external data disabled by default",
    "browser": "Isolated Playwright / Chrome DevTools",
    "complex_review": "T3 independent review, manual dispatch only",
}
def now():
    return datetime.now(timezone.utc).isoformat()
def env():
    allowed = {"SYSTEMROOT","WINDIR","SYSTEMDRIVE","COMSPEC","PATH","PATHEXT","TEMP","TMP","USERPROFILE","APPDATA","LOCALAPPDATA","HOMEDRIVE","HOMEPATH","USERNAME","OS","PROCESSOR_ARCHITECTURE","NUMBER_OF_PROCESSORS"}
    return {k:v for k,v in os.environ.items() if k.upper() in allowed}
def invoke(args, timeout=15):
    p = subprocess.run([str(a) for a in args], cwd=PROJECT, env=env(),
                       shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, p.stdout
def git(*args):
    # Scope trust to this known repository and this read-only invocation only.
    code, out = invoke([GIT, "--no-optional-locks", "-c", "safe.directory="+PROJECT.as_posix(),
                        "-c", "core.fsmonitor=false", "-C", PROJECT, *args])
    if code:
        raise RuntimeError("Git read-only command failed: " + str(code))
    return out.strip()
def snapshot():
    head = git("rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40,64}", head):
        raise RuntimeError("Invalid HEAD")
    tracked = git("status", "--porcelain=v1", "--untracked-files=no")
    untracked = git("ls-files", "--others", "--exclude-standard")
    return {"head":head,"tracked_clean":not tracked,"tracked_changes":len(tracked.splitlines()) if tracked else 0,
            "untracked_count":len(untracked.splitlines()) if untracked else 0}
def resources():
    class Mem(ctypes.Structure):
        _fields_ = [("length",ctypes.c_ulong),("load",ctypes.c_ulong)] + [(k,ctypes.c_ulonglong) for k in ("total","avail","page_total","page_avail","virt_total","virt_avail","extended")]
    m = Mem()
    m.length = ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        raise OSError("Memory status unavailable")
    disk = shutil.disk_usage(ROOT)
    return {"disk_free_gib":round(disk.free/2**30,2),"ram_available_gib":round(m.avail/2**30,2),
            "ram_total_gib":round(m.total/2**30,2),"memory_load_pct":m.load,
            "test_resources_ok":disk.free>=2*2**30}
def route(kind):
    if kind not in ROUTES:
        raise ValueError("Unknown workload")
    return {"workload":kind,"recommendation":ROUTES[kind],"automatic_model_dispatch":False}
@contextmanager
def db():
    c = sqlite3.connect(DB, timeout=5)
    try:
        with c:
            c.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, created TEXT, finished TEXT, profile TEXT, head TEXT, state TEXT, result TEXT)")
            yield c
    finally:
        c.close()
def history(limit=10):
    if not 1<=limit<=30:
        raise ValueError("limit must be 1..30")
    with db() as c:
        return [{"id":i,"created":a,"finished":b,"profile":p,"head":h,"state":s,"result":json.loads(r) if r else None}
                for i,a,b,p,h,s,r in c.execute("SELECT id,created,finished,profile,head,state,result FROM runs ORDER BY created DESC LIMIT ?",(limit,))]
def latest_runs():
    # Query each profile independently rather than truncate before selecting it.
    out={}
    with db() as c:
        for p in PROFILES:
            row=c.execute("SELECT id,head,state,result FROM runs WHERE profile=? ORDER BY created DESC LIMIT 1",(p,)).fetchone()
            if row:
                i,h,s,r=row
                out[p]={"id":i,"head":h,"state":s,"result":json.loads(r) if r else None}
        active=[r[0] for r in c.execute("SELECT id FROM runs WHERE state='running'")]
    return out,active

def run_profile(profile):
    if profile not in PROFILES:
        raise ValueError("Unknown test profile")
    if not resources()["test_resources_ok"]:
        raise RuntimeError("Resource floor not met")
    before=snapshot()
    if not before["tracked_clean"]:
        raise RuntimeError("Tracked changes present; refusing to execute tests")
    if before["head"] != REVIEWED_HEAD:
        raise RuntimeError("HEAD differs from reviewed test baseline")
    rid=uuid.uuid4().hex
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM runs WHERE state='running' LIMIT 1").fetchone():
            raise RuntimeError("A prior run is active or interrupted. Inspect history before recovery.")
        c.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",(rid,now(),None,profile,before["head"],"running",None))
    started=time.monotonic()
    result={"passed":False}
    try:
        if snapshot() != before:
            raise RuntimeError("Workspace changed during preflight")
        code,out=invoke([NODE,"--max-old-space-size=768","--test-reporter=tap",*PROFILES[profile]],timeout=60)
        # Store counts only, not command output or credentials.
        counts={}
        for key in ("tests","pass","fail","skipped","cancelled","todo"):
            match=re.search(r"(?m)^[^\w\r\n]*"+key+r"\s+(\d+)\s*$",out)
            if match: counts[key]=int(match.group(1))
        after=snapshot()
        result={"exit_code":code,"counts":counts,"same_head":after["head"]==before["head"],
                "tracked_clean_after":after["tracked_clean"],"seconds":round(time.monotonic()-started,2)}
        expected=EXPECTED[profile]
        result["passed"]=(code==0 and counts.get("tests")==expected and counts.get("pass")==expected
                          and all(counts.get(k)==0 for k in ("fail","skipped","cancelled","todo"))
                          and result["same_head"] and result["tracked_clean_after"])
    except subprocess.TimeoutExpired:
        result={"passed":False,"error":"timeout","seconds":round(time.monotonic()-started,2)}
    except Exception as e:
        result={"passed":False,"error":type(e).__name__}
    finally:
        with db() as c:
            c.execute("UPDATE runs SET finished=?,state=?,result=? WHERE id=?",(now(),"passed" if result["passed"] else "failed",json.dumps(result),rid))
    return {"id":rid,"profile":profile,"head":before["head"],**result}

if __name__=="__main__":
    print(json.dumps({"snapshot":snapshot(),"resources":resources(),"routes":[route(k) for k in ROUTES],"history":history()},indent=2))
