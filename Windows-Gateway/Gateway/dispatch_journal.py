"""Durable handoff to an authorized connector caller, not a network/model client."""
import hashlib,json,re
import coordination as coord
import plan_engine as plans
import workflow as w

PROFILE="synthetic_continuity_audit"
MODEL="gpt-6-luna"
TERMINAL=("completed","failed","interrupted","cancelled","needs_review")
PROMPT="Reasoning only. Do not use tools, commands, files, network, agents or request permissions. Expected ordinals 0 through 4; observed 0,1,3,4. Reply exactly as JSON with keys missing and complete."
def encode(value):return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)
def request_id(value):
    if not isinstance(value,str) or not re.fullmatch("[0-9a-f]{32}",value):raise ValueError("Stable 32-hex request ID required")
    return value
def spec(i):
    return {"scratch":True,"title":"Gateway journal synthetic audit","generateTitle":False,"modelSelection":{"provider":"codex","instanceId":"codex","model":MODEL,"options":{"reasoningEffort":"low","serviceTier":"default"}},"runtimeMode":"approval-required","interactionMode":"plan","clientRequestId":"gateway-journal-"+request_id(i),"message":PROMPT}
def preview(profile,i):
    if profile!=PROFILE:raise ValueError("Only fixed synthetic audit supported")
    launch=spec(i)
    digest=hashlib.sha256(encode(launch).encode()).hexdigest()
    return {"profile":PROFILE,"request_id":i,"digest":digest,"reservation_owner":"dispatch-"+i,"required_resources":["heavy-work"],"requires_live_catalog_check":True,"connector_launch":launch,"local_network_dispatch":False,"automatic_retry":False}
def table(c):
    c.execute("CREATE TABLE IF NOT EXISTS dispatch_journal(request_id TEXT PRIMARY KEY,digest TEXT NOT NULL,created TEXT NOT NULL,updated TEXT NOT NULL,state TEXT NOT NULL,thread_id TEXT,run_id TEXT,receipt TEXT)")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS dispatch_one_active ON dispatch_journal((1)) WHERE state IN ('sending','accepted')")
def read(c,i):
    row=c.execute("SELECT * FROM dispatch_journal WHERE request_id=?",(request_id(i),)).fetchone()
    if not row:raise ValueError("Unknown dispatch request")
    r=dict(row)
    if r["digest"]!=preview(PROFILE,i)["digest"]:raise RuntimeError("Dispatch specification changed")
    r["receipt"]=json.loads(r["receipt"]) if r["receipt"] else None
    r["client_request_id"]=spec(i)["clientRequestId"]
    r["automatic_retry"]=False
    r["receipt_authentication"]="connector caller report; not independently authenticated by local journal"
    return r
def status(i):
    with plans.db() as c:
        table(c);return read(c,i)
def prepare(profile,i,digest):
    p=preview(profile,i)
    if digest!=p["digest"]:raise ValueError("Exact dispatch digest required")
    with plans.db() as c:
        table(c);c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT digest FROM dispatch_journal WHERE request_id=?",(i,)).fetchone()
        if row is None:c.execute("INSERT INTO dispatch_journal VALUES(?,?,?,?,?,?,?,?)",(i,digest,plans.now(),plans.now(),"prepared",None,None,None))
        elif row["digest"]!=digest:raise ValueError("Request ID already bound")
        return read(c,i)
def begin(i,digest,reservation_id,catalog_confirmed=False):
    p=preview(PROFILE,i)
    if digest!=p["digest"] or catalog_confirmed is not True:raise ValueError("Exact digest and live catalog confirmation required")
    current=status(i)
    if current["state"]!="prepared":return {**current,"launch_allowed":False,"reconcile_only":True}
    if not isinstance(reservation_id,str) or not re.fullmatch("[0-9a-f]{32}",reservation_id):raise ValueError("Exact reservation ID required")
    limits=w.resources()
    if limits["disk_free_gib"]<2:return {**current,"launch_allowed":False,"deferred":"disk_floor"}
    with coord.transaction(coord.DB) as lock:
        held=next((r for r in coord.owned_rows(lock,reservation_id) if r["resource"]=="heavy-work"),None)
        if held is None or held["owner"]!=p["reservation_owner"]:raise ValueError("Caller must hold exact dispatch reservation")
        if lock.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reservation_runs'").fetchone():
            linked=lock.execute("SELECT run_id,state,mode FROM reservation_runs WHERE token=?",(reservation_id,)).fetchone()
            if linked is not None and (linked['run_id']!=i or linked['state']!='active' or linked['mode']!='external' or not lock.execute("SELECT 1 FROM reservation_workers WHERE run_id=? AND worker_id=? AND state='active' AND provider='t3'",(i,i)).fetchone()):raise ValueError("Lifecycle dispatch requires matching registered active worker")
        with plans.db() as c:
            table(c);c.execute("BEGIN IMMEDIATE");r=read(c,i)
            if r["state"]!="prepared":return {**r,"launch_allowed":False,"reconcile_only":True}
            active=c.execute("SELECT 1 FROM dispatch_journal WHERE state IN ('sending','accepted')").fetchone()
            if active:return {**r,"launch_allowed":False,"deferred":"unresolved_dispatch"}
            c.execute("UPDATE dispatch_journal SET state='sending',updated=? WHERE request_id=?",(plans.now(),i))
            return {**read(c,i),"launch_allowed":True,"connector_launch":p["connector_launch"]}
def opaque(v):
    if not isinstance(v,str) or not re.fullmatch(r"[A-Za-z0-9%:._-]{1,512}",v):raise ValueError("Invalid connector identity")
    return v
def normalize(i,report):
    keys={"client_request_id","thread_id","run_id","state","provider","requested_model","executed_model","result","usage"}
    if not isinstance(report,dict) or set(report)!=keys:raise ValueError("Exact receipt fields required")
    if report["client_request_id"]!=spec(i)["clientRequestId"] or report["provider"]!="codex" or report["requested_model"]!=MODEL:raise ValueError("Connector receipt route mismatch")
    opaque(report["thread_id"]);opaque(report["run_id"])
    state=report["state"]
    if state not in ("accepted","completed","failed","interrupted","cancelled"):raise ValueError("Unsupported connector state")
    actual=report["executed_model"]
    if actual is not None:opaque(actual)
    result=report["result"]
    if result is not None and (not isinstance(result,dict) or set(result)!={"missing","complete"} or type(result["missing"]) is not int or type(result["complete"]) is not bool):raise ValueError("Unexpected synthetic result")
    if state!="completed" and result is not None:raise ValueError("Non-completed result must be null")
    usage=report["usage"]
    if usage is not None:
        if not isinstance(usage,dict) or not usage or set(usage)-{"input_tokens","output_tokens","cached_input_tokens","reasoning_tokens"} or any(type(v) is not int or not 0<=v<=100000000 for v in usage.values()):raise ValueError("Only provider-reported integer token fields")
        if "cached_input_tokens" in usage and "input_tokens" in usage and usage["cached_input_tokens"]>usage["input_tokens"]:raise ValueError("Cached input exceeds total input")
    if state=="accepted" and (actual is not None or usage is not None):raise ValueError("Accepted receipt must not claim execution or usage")
    decision=state
    if state=="completed" and (actual!=MODEL or result!={"missing":2,"complete":False}):decision="needs_review"
    return decision,report
def record(i,digest,report):
    p=preview(PROFILE,i)
    if digest!=p["digest"]:raise ValueError("Exact dispatch digest required")
    decision,report=normalize(i,report)
    serialized=encode(report)
    with plans.db() as c:
        table(c);c.execute("BEGIN IMMEDIATE");r=read(c,i)
        if r["receipt"]==report:return r
        if r["state"] not in ("sending","accepted"):raise ValueError("Dispatch is not awaiting a receipt")
        if r["thread_id"] is not None and (r["thread_id"]!=report["thread_id"] or r["run_id"]!=report["run_id"]):raise ValueError("Connector run identity changed")
        if r["state"]=="accepted" and decision=="accepted":raise ValueError("Accepted receipt changed")
        c.execute("UPDATE dispatch_journal SET state=?,thread_id=?,run_id=?,receipt=?,updated=? WHERE request_id=?",(decision,report["thread_id"],report["run_id"],serialized,plans.now(),i))
        return read(c,i)
def cancel_prepared(i,digest):
    if digest!=preview(PROFILE,i)["digest"]:raise ValueError("Exact dispatch digest required")
    with plans.db() as c:
        table(c);c.execute("BEGIN IMMEDIATE");r=read(c,i)
        if r["state"]=="cancelled":return r
        if r["state"]!="prepared":raise ValueError("Uncertain or active external call requires connector reconciliation")
        c.execute("UPDATE dispatch_journal SET state='cancelled',updated=? WHERE request_id=?",(plans.now(),i))
        return read(c,i)
