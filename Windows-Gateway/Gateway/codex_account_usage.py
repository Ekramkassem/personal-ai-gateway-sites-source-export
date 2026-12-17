"""On-demand official Codex account telemetry; limited user, read RPCs only."""
import hashlib,json,math,os,queue,subprocess,threading,time
from datetime import datetime,timezone,date
from pathlib import Path
import codex_usage as local
ROOT=local.ROOT
EXE=Path(r"C:/Users/YOSIF/.codex/packages/standalone/releases/0.177.3-x86_64-pc-windows-msvc/bin/codex.exe")
EXE_SHA="93964f27dbf1e66e88abb933a8dc31e8e8985228ed3a12d001edff8753d082c2"
RPCS=("account/rateLimits/read","account/usage/read")
MAX_LINE=2*1024*1024
def rate_result(result,now):
    if not isinstance(result,dict):return []
    many=result.get("rateLimitsByLimitId")
    bucket=many.get("codex") if isinstance(many,dict) else None
    if not isinstance(bucket,dict):
        bucket=result.get("rateLimits")
        if not isinstance(bucket,dict) or bucket.get("limitId")!="codex":return []
    normalized={"limit_id":"codex"}
    for k in ("primary","secondary"):
        x=bucket.get(k)
        if isinstance(x,dict):
            normalized[k]={"window_minutes":x.get("windowDurationMins"),"used_percent":x.get("usedPercent"),"resets_at":x.get("resetsAt")}
    out=local.windows(normalized,now,now)
    for x in out:x["source"]="official_codex_account_rateLimits_read"
    return sorted(out,key=lambda x:x["window_minutes"])
def token_result(result):
    if not isinstance(result,dict):return {"summary":{},"daily":[],"daily_truncated":False}
    def integer(v):return type(v) is int and 0<=v<=10**15
    s=result.get("summary")
    summary={k:s[k] for k in ("lifetimeTokens","peakDailyTokens") if isinstance(s,dict) and integer(s.get(k))}
    raw=result.get("dailyUsageBuckets")
    daily={}
    if isinstance(raw,list):
        for r in raw[:1000]:
            if not isinstance(r,dict) or not isinstance(r.get("startDate"),str) or not integer(r.get("tokens")):continue
            try:d=date.fromisoformat(r["startDate"])
            except ValueError:continue
            if d.isoformat()!=r["startDate"]:continue
            if d.isoformat() in daily and daily[d.isoformat()]!=r["tokens"]:
                return {"summary":summary,"daily":[],"daily_truncated":True,"daily_conflict":True}
            daily[d.isoformat()]=r["tokens"]
    return {"summary":summary,"daily":[{"date":k,"tokens":daily[k]} for k in sorted(daily)[-30:]],"daily_truncated":isinstance(raw,list) and (len(raw)>1000 or len(daily)>30)}
def read_account():
    local.guard()
    import uuid
    import coordination as coord
    import reservation_lifecycle as life
    try:
        with life.managed(uuid.uuid4().hex,"codex-account-usage-"+uuid.uuid4().hex[:12],["heavy-work"]) as receipt:
            r=_read_account()
            if r["status"]!="ok":receipt["outcome"]="failed"
            return r
    except coord.ResourceBusy:
        return {"status":"resource_busy","rate_limits":[],"account_tokens":None,"model_requests":0}
def _read_account():
    local.guard()
    import workflow
    def exact_binary():
        if not local.regular(EXE) or not EXE.is_file():return False
        with EXE.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()==EXE_SHA
    if not exact_binary():
        return {"status":"binary_changed_review_required","rate_limits":[],"account_tokens":None,"model_requests":0}
    env={k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT","WINDIR","SYSTEMDRIVE","PATH","PATHEXT","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","HOMEDRIVE","HOMEPATH","COMSPEC","USERNAME","USERDOMAIN","PROGRAMDATA","PROGRAMFILES","PROGRAMFILES(X86)"}}
    env["CODEX_HOME"]=str(local.HOME)
    proc=subprocess.Popen([str(EXE),"app-server","--listen","stdio://"],cwd=str(ROOT),env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
    inbox=queue.Queue(maxsize=64);stop=threading.Event()
    def reader():
        try:
            for _ in range(256):
                if stop.is_set():break
                line=proc.stdout.readline(MAX_LINE+1)
                if not line or len(line)>MAX_LINE:break
                try:msg=json.loads(line)
                except (ValueError,RecursionError):continue
                if isinstance(msg,dict):
                    try:inbox.put(msg,timeout=.5)
                    except queue.Full:break
        finally:
            try:inbox.put_nowait(None)
            except queue.Full:pass
    t=threading.Thread(target=reader,daemon=True);t.start()
    deadline=time.monotonic()+25
    def send(method,ident=None,params=None):
        if method not in ("initialize","initialized",*RPCS):raise RuntimeError("Method denied")
        msg={"method":method}
        if ident is not None:msg["id"]=ident
        if params is not None:msg["params"]=params
        proc.stdin.write((json.dumps(msg)+"\n").encode("utf-8"));proc.stdin.flush()
    def wait(ident):
        while time.monotonic()<deadline:
            try:m=inbox.get(timeout=max(.01,deadline-time.monotonic()))
            except queue.Empty:break
            if m is None:break
            if "method" in m and "id" in m:raise RuntimeError("Unexpected server request")
            if m.get("id")==ident:
                return m.get("result") if "error" not in m else None
        raise TimeoutError("Response unavailable")
    out={"status":"unavailable","rate_limits":[],"account_tokens":None,"model_requests":0}
    try:
        send("initialize",1,{"clientInfo":{"name":"personal-ai-gateway-usage","title":"Gateway Usage","version":"0.14"}})
        if not isinstance(wait(1),dict):raise RuntimeError("Initialize refused")
        send("initialized")
        send(RPCS[0],2,{})
        r=wait(2);now=time.time()
        out["observed_utc"]=local.iso(now)
        out["rate_limits"]=rate_result(r,now)
        out["status"]="ok" if out["rate_limits"] else "rate_limits_unavailable"
        send(RPCS[1],3,{})
        try:
            a=wait(3)
            if isinstance(a,dict):out["account_tokens"]=token_result(a)
        except Exception:out["account_tokens"]=None
    except Exception as e:
        out["error_type"]=type(e).__name__
    finally:
        stop.set()
        try:proc.stdin.close()
        except OSError:pass
        try:proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:proc.wait(timeout=3)
            except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=3)
        out["owned_process_exited"]=proc.poll() is not None
        t.join(timeout=1)
    out["source"]="installed_codex_app_server_current_login"
    out["scope_note"]="Current installed CLI account; local session logs are not independently account-matched. Official account activity may lag. No paid inference, login, reset, or account switch requested."
    return out
def publish_live():
    result=read_account()
    base=ROOT/"Logs"/"CodexUsage"
    base.mkdir(exist_ok=True)
    if not local.regular(base):raise RuntimeError("Output folder identity changed")
    import uuid
    attempt={**result,"attempted_utc":local.iso(time.time())}
    def save(name,data):
        tmp=base/(name+"-"+uuid.uuid4().hex+".tmp")
        with tmp.open("x",encoding="utf-8") as f:json.dump(data,f,indent=2)
        tmp.replace(base/name)
    save("attempt.json",attempt)
    if result.get("status")=="ok" and result.get("owned_process_exited") is True:save("account.json",result)
    return result
if __name__=="__main__":
    import sys
    local.guard()
    if sys.argv[1:]:raise SystemExit(2)
    r=publish_live()
    raise SystemExit(0 if r["status"]=="ok" and r["owned_process_exited"] else 1)
