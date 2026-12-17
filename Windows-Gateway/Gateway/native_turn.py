"""Bounded native app-server protocol. Preview only until live proof is verified."""
import hashlib,json,os,queue,subprocess,threading,time,uuid
from pathlib import Path
import native_console as n
import codex_account_usage as a
import codex_usage as local
import workflow
import reservation_lifecycle as life
ROOT=n.ROOT
BRAIN=Path(r"C:/Users/YOSIF/Documents/ChatGPT/NT8 scalping brain/Brain-Studio-Recovery")
SOURCE_LOG=local.HOME/"sessions/2026/12/12/rollout-2026-12-12T07-22-51-01a268b4-39a2-78b2-aa3d-faabb627ad05.jsonl"
SOURCE_SHA="8beb3886e2b5da837e7b917ff8c2d47084cab3a22753d77e8b201e25ee91b52f"
MAX_LINE=32*1024*1024
MAX_QUEUED_BYTES=40*1024*1024
METHODS={"initialize","initialized","account/read","account/rateLimits/read","model/list","thread/read","thread/goal/get","thread/fork","thread/start","thread/resume","mcpServerStatus/list","config/read","turn/start","turn/interrupt"}
def sha(p):
    with p.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
class RPCError(RuntimeError):
    def __init__(self,message,method=None,code=None,category=None):
        super().__init__(message)
        self.method=method;self.code=code;self.category=category
class CleanupUncertain(RPCError):
    """Owned process termination could not be proven; keep reservation."""
def close_checked(rpc):
    try:
        if rpc.close() is not True:raise CleanupUncertain("Owned transport cleanup unverified")
    except CleanupUncertain:raise
    except BaseException as exc:raise CleanupUncertain("Owned transport cleanup unverified") from exc

def refusal(method,error):
    # Classify in memory, never persist arbitrary server text/configuration.
    error=error if isinstance(error,dict) else {}
    message=str(error.get("message","")).lower()[:4096]
    code=error.get("code")
    categories=(("not_materialized",("not materialized","not yet materialized","rollout is empty","empty rollout","no rollout","not persisted")),("no_active_turn",("no active turn","no in-progress turn","not running","not active","no turn in progress")),("turn_mismatch",("turn id mismatch","turnid mismatch","turn mismatch","unexpected turn")),("thread_missing",("thread not found","unknown thread","no thread","thread does not exist")),("invalid_params",("invalid params","invalid parameter","missing field","unknown field")))
    category=next((label for label,terms in categories if any(t in message for t in terms)),"other")
    return RPCError("RPC refused: "+method+" ("+category+")",method,code if type(code) is int else None,category)

class Transport:
    def __init__(self,disabled_servers=(),isolated=False,coding=False):
        if not local.regular(a.EXE) or sha(a.EXE)!=a.EXE_SHA:raise RuntimeError("Codex executable changed")
        # The limited-user worker must be able to assign its child to a kill-on-close job.
        import win32job,win32api,win32con
        self.win32job=win32job;self.win32api=win32api
        self.job=win32job.CreateJobObject(None,"Local\\AIWorkspace-native-"+uuid.uuid4().hex)
        self.p=None;self.reader=None;self.writer=None;self.stop=threading.Event();self.q=queue.Queue(maxsize=64);self.seq=0
        self.fault=threading.Event();self.fault_reason=None;self.fault_lock=threading.Lock()
        self.queued_bytes=0;self.queue_lock=threading.Lock()
        assigned=False
        try:
            info=win32job.QueryInformationJobObject(self.job,win32job.JobObjectExtendedLimitInformation)
            limits=info["BasicLimitInformation"]
            limits["LimitFlags"]=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.job,win32job.JobObjectExtendedLimitInformation,info)
            env={k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT","WINDIR","SYSTEMDRIVE","PATH","PATHEXT","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","HOMEDRIVE","HOMEPATH","COMSPEC","USERNAME","USERDOMAIN","PROGRAMDATA","PROGRAMFILES","PROGRAMFILES(X86)"}}
            env["CODEX_HOME"]=str(local.HOME)
            import re
            names=sorted(set(disabled_servers))
            if len(names)>100 or any(not isinstance(x,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",x) for x in names):raise ValueError("Unsupported MCP identity")
            flags=[]
            # Only override real configured MCP registrations. Built-ins are feature-controlled.
            for name in names:flags.extend(["-c","mcp_servers."+name+".enabled=false"])
            if isolated:
                flags.extend(["-c","features.apps=false","-c","features.plugins=false","-c","features.shell_tool="+("true" if coding else "false"),"-c","features.request_permissions_tool=false","-c","features.hooks=false","-c","features.memories=false","-c","features.node_repl=false","-c","features.js_repl=false"])
            self.p=subprocess.Popen([str(a.EXE),*flags,"app-server","--listen","stdio://"],cwd=str(ROOT),env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
            # No protocol request is issued before the job assignment succeeds.
            h=win32api.OpenProcess(win32con.PROCESS_SET_QUOTA|win32con.PROCESS_TERMINATE,False,self.p.pid)
            try:
                win32job.AssignProcessToJobObject(self.job,h);assigned=True
            finally:win32api.CloseHandle(h)
            self.reader=threading.Thread(target=self._read,daemon=True);self.reader.start()
        except BaseException:
            try:
                if assigned:close_checked(self)
                else:
                    try:
                        if self.p is not None:
                            self.p.kill();self.p.wait(timeout=5)
                    finally:win32api.CloseHandle(self.job)
            except BaseException as exc:raise CleanupUncertain("Transport startup cleanup unverified") from exc
            raise
    def _fail(self,reason):
        with self.fault_lock:
            if not self.fault.is_set():
                self.fault_reason=reason;self.fault.set()
    def _check(self):
        if self.fault.is_set():raise RPCError("Transport failed: "+str(self.fault_reason))
    def _read(self):
        # Queue encoded frames, not decoded object trees; both count and bytes are bounded.
        try:
            while not self.stop.is_set():
                line=self.p.stdout.readline(MAX_LINE+1)
                if not line:
                    if not self.stop.is_set():self._fail("unexpected_eof")
                    return
                if len(line)>MAX_LINE or not line.endswith(b"\n"):
                    self._fail("invalid_frame_size_or_framing");return
                # Backpressure, not an artificial failure when SQLite/UI lags.
                while not self.stop.is_set():
                    with self.queue_lock:
                        if self.queued_bytes+len(line)<=MAX_QUEUED_BYTES:
                            try:self.q.put_nowait(line)
                            except queue.Full:pass
                            else:
                                self.queued_bytes+=len(line);break
                    self.stop.wait(.02)
        except (OSError,ValueError):
            if not self.stop.is_set():self._fail("reader_io")
        except BaseException:
            if not self.stop.is_set():self._fail("reader_failure")
    def send(self,method,params=None,notify=False,deadline=None):
        if method not in METHODS:raise ValueError("Denied RPC method")
        deadline=time.monotonic()+20 if deadline is None else deadline
        self._check()
        if self.writer is not None and self.writer.is_alive():
            self._fail("previous_write_active");self._check()
        m={"method":method}
        if params is not None:m["params"]=params
        if not notify:self.seq+=1;m["id"]=self.seq
        wire=(json.dumps(m,ensure_ascii=False)+"\n").encode()
        if len(wire)>MAX_LINE:raise RPCError("Outgoing RPC frame too large")
        if time.monotonic()>=deadline:raise RPCError("RPC deadline before write: "+method)
        done=threading.Event()
        def write():
            try:
                written=self.p.stdin.write(wire)
                if written!=len(wire):raise OSError("short write")
                self.p.stdin.flush()
            except BaseException:
                if not self.stop.is_set():self._fail("writer_io")
            finally:done.set()
        self.writer=threading.Thread(target=write,daemon=True);self.writer.start()
        if not done.wait(max(0,deadline-time.monotonic())):
            self._fail("writer_deadline")
            raise RPCError("RPC write timed out: "+method)
        self.writer.join(timeout=.1)
        self._check()
        return m.get("id")
    def event(self,deadline):
        # Drain already-received frames before surfacing EOF/fault.
        try:line=self.q.get(timeout=max(.001,min(.2,deadline-time.monotonic())))
        except queue.Empty:
            self._check();return {}
        with self.queue_lock:self.queued_bytes-=len(line)
        try:d=json.loads(line)
        except (ValueError,RecursionError):
            self._fail("invalid_json");self._check()
        if not isinstance(d,dict):
            self._fail("invalid_rpc_object");self._check()
        if "method" in d and "id" in d:raise RPCError("Approval or server request refused")
        return d
    def request(self,method,params=None,seconds=20,events=None):
        deadline=time.monotonic()+seconds
        i=self.send(method,params,deadline=deadline)
        while time.monotonic()<deadline:
            d=self.event(deadline)
            if d.get("id")==i:
                if "error" in d:raise refusal(method,d["error"])
                r=d.get("result")
                if not isinstance(r,dict):raise RPCError("Unexpected RPC response")
                return r
            if events is not None and d:events(d)
        raise RPCError("RPC timed out: "+method)
    def close(self):
        self.stop.set()
        try:
            # Closing a buffered stdin while a writer holds its lock can itself hang.
            # Terminate the owned job first, then join I/O threads before touching pipes.
            self.win32job.TerminateJobObject(self.job,0)
            self.p.wait(timeout=5)
            end=time.monotonic()+5
            clean=False
            while time.monotonic()<end:
                x=self.win32job.QueryInformationJobObject(self.job,self.win32job.JobObjectBasicAccountingInformation)
                if not x["ActiveProcesses"]:clean=True;break
                time.sleep(.05)
            if not clean:return False
            for worker in (self.writer,self.reader):
                if worker is not None:
                    worker.join(timeout=2)
                    if worker.is_alive():return False
            for stream in (self.p.stdin,self.p.stdout):
                if stream is not None:
                    try:stream.close()
                    except OSError:return False
            return True
        finally:self.win32api.CloseHandle(self.job)
def catalog(result):
    if result.get("nextCursor") not in (None,""):raise RPCError("Catalog incomplete")
    data=result.get("data")
    if not isinstance(data,list):raise RPCError("Model catalog unavailable")
    return {x.get("model"): {e.get("reasoningEffort") for e in x.get("supportedReasoningEfforts",[]) if isinstance(e,dict) and isinstance(e.get("reasoningEffort"),str)} for x in data if isinstance(x,dict) and isinstance(x.get("model"),str)}
def fetch_catalog(rpc):
    models={};defaults={};cursor=None
    for _ in range(10):
        args={"limit":100,"includeHidden":False}
        if cursor:args["cursor"]=cursor
        v=rpc.request("model/list",args,seconds=12)
        for x in v["data"]:
            name=x.get("model");eff=[e["reasoningEffort"] for e in x.get("supportedReasoningEfforts",[]) if isinstance(e,dict) and isinstance(e.get("reasoningEffort"),str)]
            if isinstance(name,str) and eff:models[name]=list(dict.fromkeys(eff));defaults[name]=x.get("defaultReasoningEffort")
        cursor=v.get("nextCursor")
        if not cursor:break
    if cursor or not models:raise RPCError("Catalog incomplete")
    import reliable_execution as r
    r.atomic(n.CATALOG_PATH,{"ok":True,"clean":True,"model_requests":0,"models":models,"defaults":defaults,"finished_utc":n.utc()},ROOT)
    n.model_catalog()
    return {k:set(v) for k,v in models.items()}
def preflight(rpc,cmd):
    rpc.request("initialize",{"clientInfo":{"name":"personal-ai-gateway-native","title":"Gateway Native Console","version":"0.15"}})
    rpc.send("initialized",notify=True)
    acct=rpc.request("account/read",{"refreshToken":False}).get("account")
    if not isinstance(acct,dict) or acct.get("type")!="chatgpt":raise RPCError("Authenticated ChatGPT subscription required")
    limits=a.rate_result(rpc.request("account/rateLimits/read",{}),time.time())
    if {x["window_minutes"] for x in limits}!={300,10080} or any(not x["fresh"] or x["remaining_percent"]<5 for x in limits):raise RPCError("Quota unavailable or below 5 percent safety floor")
    choices=fetch_catalog(rpc)
    if cmd["effort"] not in choices.get(cmd["model"],set()):raise RPCError("Requested model/effort not in live catalog")
    return limits
def advisory_transport(cmd):return session_transport(cmd,False)
def session_transport(cmd,coding=False):
    # Discover names without reading or exporting credentials/config contents.
    probe=Transport()
    names=[]
    try:
        preflight(probe,cmd)
        # Inspect only effective registration keys. No configuration values are logged or persisted.
        result=probe.request("config/read",{"includeLayers":False,"cwd":str(ROOT if coding else BRAIN)})
        config=result.get("config")
        if not isinstance(config,dict):raise RPCError("Effective config unavailable")
        configured=config.get("mcp_servers",{})
        if not isinstance(configured,dict):raise RPCError("MCP configuration unavailable")
        import re
        for name in configured:
            if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",name):raise RPCError("MCP server identity unsupported")
            names.append(name)
        del result,config,configured
    finally:
        close_checked(probe)
    rpc=Transport(disabled_servers=names,isolated=True,coding=coding)
    try:
        preflight(rpc,cmd)
        return rpc
    except BaseException:
        close_checked(rpc)
        raise
def verify_isolation(servers,config,coding=False):
    if not isinstance(servers,dict) or servers.get("nextCursor") not in (None,"") or not isinstance(servers.get("data"),list):raise RPCError("MCP status incomplete")
    if not isinstance(config,dict):raise RPCError("Effective isolation config unavailable")
    configured=config.get("mcp_servers",{})
    features=config.get("features",{})
    if not isinstance(configured,dict) or not isinstance(features,dict):raise RPCError("Isolation config unavailable")
    required=("apps","plugins","shell_tool","request_permissions_tool","hooks","memories","node_repl","js_repl")
    if any(features.get(name) is not (coding if name=="shell_tool" else False) for name in required):raise RPCError("Effective feature isolation unverified")
    if any(not isinstance(row,dict) or row.get("enabled") is not False for row in configured.values()):raise RPCError("Configured MCP disablement unverified")
    for row in servers["data"]:
        if not isinstance(row,dict):raise RPCError("Invalid MCP status")
        name=row.get("name")
        if not isinstance(name,str) or (name not in configured and name not in ("node_repl","codex_app","codex_apps","cua_repl")):raise RPCError("Unknown residual MCP registration")
        if row.get("tools")!={} or row.get("resources")!=[] or row.get("resourceTemplates")!=[]:raise RPCError("MCP capability exposed")
    return True
def thread_open(rpc,cmd):
    if n.mode_of(cmd)=="full_coding":return coding_thread_open(rpc,cmd)
    # Keep the old T3 thread protected; no silent sync after a newer T3 turn.
    import supervisor_sync as sync
    current=sync.pointer()
    if cmd["thread"]==current["thread_id"]:
        if sync.source_snapshot()["sha256"]!=current["source_sha256"]:raise RPCError("Original supervisor advanced; context reconciliation required")
    elif cmd["thread"]==n.FORK:raise RPCError("Retired supervisor; select latest context")
    params={"model":cmd["model"],"modelProvider":"openai","cwd":str(BRAIN),"sandbox":"read-only","approvalPolicy":"never","serviceTier":None}
    if cmd["thread"]=="new":
        r=rpc.request("thread/start",params)
    else:
        pre=rpc.request("thread/read",{"threadId":cmd["thread"],"includeTurns":False})["thread"]
        if pre.get("status",{}).get("type") not in ("idle","notLoaded"):raise RPCError("Thread already active")
        if pre.get("forkedFromId")==n.ORIGINAL and cmd["thread"]!=current["thread_id"]:raise RPCError("Retired supervisor; select current conversation")
        goal=rpc.request("thread/goal/get",{"threadId":cmd["thread"]})
        if "goal" not in goal or goal["goal"] is not None:raise RPCError("Existing goal or unavailable goal state")
        r=rpc.request("thread/resume",{**params,"threadId":cmd["thread"]})
    t=r.get("thread",{});tid=t.get("id");sandbox=r.get("sandbox")
    if not n.uuid_id(tid) or tid==n.ORIGINAL or (cmd["thread"]!="new" and tid!=cmd["thread"]):raise RPCError("Thread identity mismatch")
    if r.get("model")!=cmd["model"] or r.get("modelProvider")!="openai" or r.get("approvalPolicy")!="never" or not isinstance(sandbox,dict) or sandbox.get("type")!="readOnly" or sandbox.get("networkAccess") is not False or r.get("serviceTier") not in (None,"default"):raise RPCError("Effective permissions, provider or tier unverified")
    if Path(t.get("cwd","")).resolve()!=BRAIN.resolve():raise RPCError("Unexpected project directory")
    # Disabled registrations may still be listed. Require effective config AND zero
    # tool/resource exposure, not just an empty-looking status response.
    servers=rpc.request("mcpServerStatus/list",{"threadId":tid,"limit":100})
    effective=rpc.request("config/read",{"includeLayers":False,"cwd":str(BRAIN)}).get("config")
    verify_isolation(servers,effective)
    return tid
def coding_thread_open(rpc,cmd):
    if cmd["thread"] in (n.FORK,n.ORIGINAL):raise RPCError("Protected thread")
    params={"model":cmd["model"],"modelProvider":"openai","cwd":str(ROOT),"sandbox":"danger-full-access","approvalPolicy":"never","serviceTier":None}
    if cmd["thread"]=="new":r=rpc.request("thread/start",params)
    else:
        pre=rpc.request("thread/read",{"threadId":cmd["thread"],"includeTurns":False})["thread"]
        if pre.get("status",{}).get("type") not in ("idle","notLoaded") or Path(pre.get("cwd","")).resolve()!=ROOT.resolve():raise RPCError("Invalid coding continuation")
        goal=rpc.request("thread/goal/get",{"threadId":cmd["thread"]})
        if "goal" not in goal or goal["goal"] is not None:raise RPCError("Existing goal")
        r=rpc.request("thread/resume",{**params,"threadId":cmd["thread"]})
    t=r.get("thread",{});tid=t.get("id");policy=r.get("sandbox")
    if not n.uuid_id(tid) or tid in (n.FORK,n.ORIGINAL) or (cmd["thread"]!="new" and tid!=cmd["thread"]):raise RPCError("Coding thread identity mismatch")
    if r.get("model")!=cmd["model"] or r.get("modelProvider")!="openai" or r.get("approvalPolicy")!="never" or not isinstance(policy,dict) or policy.get("type")!="dangerFullAccess" or r.get("serviceTier") not in (None,"default") or Path(t.get("cwd","")).resolve()!=ROOT.resolve():raise RPCError("Effective full coding permissions unverified")
    verify_isolation(rpc.request("mcpServerStatus/list",{"threadId":tid,"limit":100}),rpc.request("config/read",{"includeLayers":False,"cwd":str(ROOT)}).get("config"),coding=True)
    return tid
def execute_turn(rpc,journal,cmd,tid,cancel,seconds=None):
    i=cmd["id"];answer="";events=[];turn=None;terminal=None;started=False;stop_sent=False;stop_refused=None
    def process(d):
        nonlocal answer,terminal,started
        if not isinstance(d,dict):return
        m=d.get("method");p=d.get("params",{})
        if not isinstance(p,dict) or p.get("threadId")!=tid:return
        if p.get("turnId") not in (None,turn):return
        if m=="turn/started":
            t=p.get("turn",{})
            if isinstance(t,dict) and t.get("id")==turn:started=True
        if m=="item/agentMessage/delta" and turn and p.get("turnId")==turn and isinstance(p.get("delta"),str):
            started=True;answer=(answer+p["delta"])[:100000]
            phase="stopping" if stop_sent else "running"
            if not journal.transition(i,{phase},phase,answer=answer):raise RPCError("Streaming journal transition lost")
        if m=="item/started" and turn and p.get("turnId")==turn:started=True
        if m=="turn/completed":
            t=p.get("turn",{})
            if isinstance(t,dict) and t.get("id")==turn and t.get("status") in ("completed","failed","interrupted"):terminal=t["status"]
    def request_stop():
        nonlocal stop_sent,stop_refused
        stop_sent=True
        journal.transition(i,{"running"},"stopping")
        try:rpc.request("turn/interrupt",{"threadId":tid,"turnId":turn},seconds=8,events=process)
        except RPCError as e:
            # A completion may race an interrupt. Keep consuming events, never resend
            # the model request and never treat refusal as confirmed cancellation.
            stop_refused=e
    if cancel.is_set():
        journal.transition(i,{"admitted"},"cancelled");return
    if not journal.transition(i,{"admitted"},"sending",thread=tid,sent_input_sha=n.input_digest(cmd)):raise RPCError("Admission lost")
    buffered_bytes=0
    def before_ack(d):
        nonlocal buffered_bytes
        buffered_bytes+=len(json.dumps(d,ensure_ascii=False).encode("utf-8"))
        if len(events)>=256 or buffered_bytes>8*1024*1024:raise RPCError("Pre-ack event budget exceeded; reconcile")
        events.append(d)
    r=rpc.request("turn/start",{"threadId":tid,"input":[{"type":"text","text":n.request_text(cmd),"textElements":[]}],"model":cmd["model"],"effort":cmd["effort"],"approvalPolicy":"never","serviceTier":None,"sandboxPolicy":({"type":"dangerFullAccess"} if n.mode_of(cmd)=="full_coding" else {"type":"readOnly","networkAccess":False})},seconds=30,events=before_ack)
    initial=r.get("turn",{});turn=initial.get("id")
    if not n.uuid_id(turn):raise RPCError("Turn acknowledgement missing")
    if not journal.transition(i,{"sending"},"running",turn=turn):raise RPCError("Turn binding lost")
    if initial.get("status") in ("completed","failed","interrupted"):terminal=initial["status"]
    for d in events:process(d)
    deadline=float("inf") if seconds is None else time.monotonic()+seconds
    while terminal is None and time.monotonic()<deadline:
        if cancel.is_set() and started and not stop_sent:request_stop()
        if terminal is None:process(rpc.event(deadline))
    if terminal is None and not stop_sent and started:
        # A local deadline is not a user cancellation. Keep the durable identity
        # uncertain for reconciliation instead of requesting provider interruption.
        raise RPCError("Local observation deadline; reconcile exact turn")
    if terminal is None:raise RPCError("Terminal state unverified; reconcile"+(" after interrupt refusal" if stop_refused else ""))
    # Persist only an independently confirmed terminal turn. Events alone are insufficient.
    r=rpc.request("thread/read",{"threadId":tid,"includeTurns":True},seconds=25)
    t=r.get("thread",{})
    if t.get("id")!=tid:raise RPCError("Persisted thread identity mismatch")
    turns=t.get("turns",[])
    actual=next((x for x in turns if x.get("id")==turn),None)
    if not actual or actual.get("status")!=terminal:raise RPCError("Persisted terminal state mismatch")
    text="\n\n".join(x["text"] for x in actual.get("items",[]) if x.get("type")=="agentMessage" and isinstance(x.get("text"),str))[:100000]
    fields={"answer":text}
    if terminal!="completed" and answer and (not text or (answer.startswith(text) and len(text)<len(answer))):
        fields={"answer":answer,"error":"Partial streamed response; provider did not persist the full text"}
    elif terminal=="completed" and answer and not text:
        raise RPCError("Completed provider turn missing streamed text; reconcile")
    if not journal.transition(i,{"running","stopping"},terminal,**fields):raise RPCError("Terminal journal transition lost")
def persisted_user_text(item):
    if not isinstance(item,dict) or item.get("type")!="userMessage":return None
    content=item.get("content")
    if not isinstance(content,list) or not content or any(not isinstance(x,dict) or x.get("type")!="text" or not isinstance(x.get("text"),str) for x in content):return None
    return "".join(x["text"] for x in content)

def recovery_evidence(row,t):
    if not row or not isinstance(t,dict) or t.get("id")!=row["thread"] or not isinstance(t.get("cwd"),str) or Path(t["cwd"]).resolve()!=(ROOT if n.mode_of(row)=="full_coding" else BRAIN).resolve() or t.get("status",{}).get("type") not in ("idle","notLoaded"):return None
    turns=t.get("turns")
    if not isinstance(turns,list) or any(not isinstance(v,dict) or not isinstance(v.get("items"),list) for v in turns):return None
    marker=row.get("sent_input_sha")
    if marker:
        if marker!=n.input_digest(row):return None
        expected=n.request_text(row)
        matches=[v for v in turns if any(persisted_user_text(x)==expected for x in v["items"])]
        if len(matches)!=1 or sum(persisted_user_text(x)==expected for x in matches[0]["items"])!=1:return None
        if row.get("turn") is not None and matches[0].get("id")!=row["turn"]:return None
    elif n.uuid_id(row.get("turn")):
        matches=[v for v in turns if v.get("id")==row["turn"]]
    else:return None
    if len(matches)!=1:return None
    v=matches[0]
    if not n.uuid_id(v.get("id")) or v.get("status") not in ("completed","failed","interrupted"):return None
    answer="\n\n".join(x["text"] for x in v["items"] if isinstance(x,dict) and x.get("type")=="agentMessage" and isinstance(x.get("text"),str))
    if len(answer)>100000:return None
    return (v["id"],v["status"],answer,marker)

def reconcile(journal,i):
    """Read-only explicit reconciliation, including uniquely marked lost acknowledgements."""
    row=journal.get(i)
    if not row or row["state"]!="uncertain" or not n.uuid_id(row.get("thread")) or row["thread"]==n.ORIGINAL or not (n.uuid_id(row.get("turn")) or row.get("sent_input_sha")):return False
    local.guard()
    reservation=life.begin(uuid.uuid4().hex,"native-reconcile-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
    if not reservation.get("acquired"):return False
    rpc=None;uncertain=False;evidence=None
    try:
        rpc=Transport()
        rpc.request("initialize",{"clientInfo":{"name":"gateway-reconcile","version":"0.15"}});rpc.send("initialized",notify=True)
        t=rpc.request("thread/read",{"threadId":row["thread"],"includeTurns":True},seconds=25).get("thread",{})
        evidence=recovery_evidence(row,t)
    except CleanupUncertain:uncertain=True
    except (RuntimeError,ValueError,OSError,KeyError,TypeError):pass
    finally:
        try:
            if rpc:close_checked(rpc)
        except CleanupUncertain:uncertain=True
        if not uncertain:life.complete(reservation["run_id"],reservation["reservation_id"],"completed" if evidence else "failed",work_stopped=True)
    return bool(evidence and not uncertain and journal.reconcile_verified(i,row["thread"],*evidence))

def run(journal,cmd,cancel):
    # No inference path is reachable without a separately verified exact-source gate.
    if not n.live_gate() or (n.mode_of(cmd)=="full_coding" and not n.coding_gate()):
        journal.transition(cmd["id"],{"queued"},"blocked",error="Live native integration not yet verified");return
    if not journal.transition(cmd["id"],{"queued"},"admitted"):return
    i=cmd["id"];reservation=None;rpc=None;clean=False;cleanup_uncertain=False
    try:
        local.guard()
        reservation=life.begin(uuid.uuid4().hex,"native-console-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
        if not reservation.get("acquired"):raise RuntimeError("Run tracking admission failed")
        if cancel.is_set():journal.transition(i,{"admitted"},"cancelled");return
        rpc=session_transport(cmd,True) if n.mode_of(cmd)=="full_coding" else advisory_transport(cmd)
        if cancel.is_set():journal.transition(i,{"admitted"},"cancelled");return
        tid=thread_open(rpc,cmd)
        execute_turn(rpc,journal,cmd,tid,cancel)
    except Exception as e:
        cleanup_uncertain=isinstance(e,CleanupUncertain)
        row=journal.get(i)
        state=row["state"]
        if state in ("sending","running","stopping"):
            journal.transition(i,{state},"uncertain",error=("Provider state requires reconciliation; do not retry: "+str(e)[:120]) if isinstance(e,RPCError) else "Provider state requires reconciliation; do not retry")
        elif state=="admitted":journal.transition(i,{"admitted"},"blocked",error=str(e)[:220] if isinstance(e,(RPCError,RuntimeError)) else type(e).__name__)
    finally:
        try:
            if rpc:close_checked(rpc)
            clean=not cleanup_uncertain
        except CleanupUncertain:clean=False
        finally:
            if reservation and reservation.get("acquired") and clean:
                life.complete(reservation["run_id"],reservation["reservation_id"],"completed" if journal.get(i)["state"]=="completed" else "failed",work_stopped=True)
