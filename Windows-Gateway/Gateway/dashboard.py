"""Read-only aggregate dashboard; no credentials, prompts, raw receipts, or network."""
import html,json,math,sqlite3,time
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
import workflow

ROOT=Path(__file__).resolve().parent.parent
MAX_ROWS=1000
FIELDS=("input_tokens","output_tokens","cached_input_tokens","reasoning_tokens")
STATES=frozenset(("queued","running","failed","completed","cancelled","waiting","active","stopped","prepared","sending","accepted","interrupted","needs_review","uncertain","pending","rejected","not_configured"))
MODELS=frozenset(("gpt-6-luna","gpt-6.1-terra","gpt-6.3-astra","gpt-6.2-astra","gpt-6.2-sol"))
TABLES={
    "reservations":("coordination.sqlite3","reservations","resource","resource"),
    "runs":("coordination.sqlite3","reservation_runs","state","updated DESC,run_id DESC"),
    "workers":("coordination.sqlite3","reservation_workers","state","updated DESC,worker_id DESC"),
    "plans":("plans.sqlite3","plans","state","created DESC,id DESC"),
    "dispatch":("plans.sqlite3","dispatch_journal","state,CASE WHEN length(receipt)<=16384 THEN receipt WHEN receipt IS NULL THEN NULL ELSE '' END","updated DESC,request_id DESC"),
    "notifications":("plans.sqlite3","completion_notifications","mail_status","updated DESC,run_id DESC"),
    "tasks":("tasks.sqlite3","tasks","state","created DESC,id DESC"),
}
RESOURCES=frozenset(("gateway-write","brain-write","handoff-write","desktop","heavy-work"))
def rows(root,key):
    db,table,columns,order=TABLES[key]
    p=root/"Memory"/db
    if not p.is_file():return {"status":"missing_database","rows":[],"truncated":False}
    # Never create tables or mutate journal/coordination records.
    try:
        with closing(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=1)) as c:
            c.execute("PRAGMA query_only=ON")
            deadline=time.monotonic()+1.0
            c.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is None:
                return {"status":"missing_table","rows":[],"truncated":False}
            data=c.execute(f"SELECT {columns} FROM {table} ORDER BY {order} LIMIT ?",(MAX_ROWS+1,)).fetchall()
        return {"status":"ok","rows":data[:MAX_ROWS],"truncated":len(data)>MAX_ROWS}
    except sqlite3.Error:
        return {"status":"unavailable","rows":[],"truncated":False}
def counts(source,allowed):
    result={}
    for row in source["rows"]:
        state=row[0] if row[0] in allowed else "other"
        result[state]=result.get(state,0)+1
    return {"status":source["status"],"sample_rows":len(source["rows"]),"truncated":source["truncated"],"counts":result}
def usage(source):
    fields={k:{"reported_runs":0,"sum":None} for k in FIELDS}
    by_model={}
    unknown=0;valid=0;invalid=0
    for state,raw in source["rows"]:
        try:
            if not isinstance(raw,str) or len(raw)>16384:raise ValueError()
            receipt=json.loads(raw)
            if not isinstance(receipt,dict):raise ValueError()
            u=receipt.get("usage")
            model=receipt.get("executed_model")
            if u is None:
                unknown+=1;continue
            if not isinstance(u,dict) or not u or set(u)-set(FIELDS) or any(type(v) is not int or not 0<=v<=100000000 for v in u.values()):
                raise ValueError()
            if "cached_input_tokens" in u and "input_tokens" in u and u["cached_input_tokens"]>u["input_tokens"]:raise ValueError()
            model=model if isinstance(model,str) and model in MODELS else "unknown_or_other"
            group=by_model.setdefault(model,{"runs":0,"fields":{}})
            group["runs"]+=1;valid+=1
            for k,v in u.items():
                for target in (fields[k],group["fields"].setdefault(k,{"reported_runs":0,"sum":None})):
                    target["reported_runs"]+=1;target["sum"]=(target["sum"] or 0)+v
        except (ValueError,TypeError,RecursionError):
            if raw is None:unknown+=1
            else:invalid+=1
    return {"status":source["status"],"sample_rows":len(source["rows"]),"truncated":source["truncated"],"runs_with_reported_usage":valid,"runs_without_usage":unknown,"invalid_receipts":invalid,"fields":fields,"by_model":by_model,"cost":None,"cost_currency":None,"provenance":"locally stored connector-caller reports; not independently authenticated; partial coverage; no cost estimate"}
def bounded_json(p,max_bytes):
    try:
        if p.stat().st_size>max_bytes:return {}
        d=json.loads(p.read_text(encoding="utf-8-sig"))
        return d if isinstance(d,dict) else {}
    except (OSError,ValueError,UnicodeError):return {}
def snapshot(root=ROOT,resource_reader=workflow.resources):
    data={k:rows(root,k) for k in TABLES}
    cfg=bounded_json(root/"Config/workspace.json",4096).get("canonical")
    version=cfg.removeprefix("Gateway/gateway_").removesuffix(".py") if isinstance(cfg,str) and cfg in tuple("Gateway/gateway_v"+str(i)+".py" for i in range(9,15)) else "unknown"
    m=bounded_json(root/"Logs/maintenance.json",65536)
    resources=resource_reader()
    resources={k:resources[k] for k in ("ram_available_gib","ram_total_gib","disk_free_gib","memory_load_pct") if type(resources.get(k)) in (float,int) and math.isfinite(resources[k]) and resources[k]>=0}
    return {"schema":"gateway-dashboard-v1","generated_utc":datetime.now(timezone.utc).isoformat(),"canonical_version":version,"snapshot_only":True,"max_rows_per_table":MAX_ROWS,"resources":resources,"maintenance":{"status":m.get("status") if m.get("status") in ("ok","failed","deferred") else "unknown","daily_verified":m.get("daily_verified") is True,"today":m.get("date")==datetime.now().date().isoformat()},"reservations":counts(data["reservations"],RESOURCES),"states":{k:counts(data[k],STATES) for k in TABLES if k!="reservations"},"usage":usage(data["dispatch"]),"network_access":False,"contains_raw_payloads":False}
def render(s,account_snapshot=None):
    import ui_theme as ui
    e=ui.E
    def display(x):return "Unknown" if x is None else e(x)
    r=s["resources"];u=s["usage"];held=s["reservations"]
    def metric(label,value,sub):
        return '<div class="metric"><small>'+e(label)+'</small><b>'+display(value)+'</b><small>'+e(sub)+'</small></div>'
    cards=metric("Available RAM",str(r["ram_available_gib"])+" GiB" if "ram_available_gib" in r else None,"System memory")+metric("Free disk",str(r["disk_free_gib"])+" GiB" if "disk_free_gib" in r else None,"Workspace storage")+metric("Memory load",str(r["memory_load_pct"])+"%" if "memory_load_pct" in r else None,"Current system snapshot")+metric("Resource reservations",held["sample_rows"],", ".join(sorted(held["counts"])) or "No held resources")
    states="".join("<tr><td>"+e(k.title())+"</td><td>"+e(v["status"])+"</td><td>"+e(v["sample_rows"])+("+" if v["truncated"] else "")+"</td><td>"+e(", ".join(f"{a}: {b}" for a,b in sorted(v["counts"].items())) or "None")+"</td></tr>" for k,v in s["states"].items())
    tokens="".join("<tr><td>"+e(k.replace("_"," ").title())+"</td><td>"+display(v["sum"])+"</td><td>"+e(v["reported_runs"])+"</td></tr>" for k,v in u["fields"].items())
    quota=""
    if isinstance(account_snapshot,dict):
        try:
            import codex_usage as cu
            report=account_snapshot.get("official_account",{})
            rates=report.get("rate_limits",[]) if report.get("status")=="ok" else account_snapshot.get("rate_limits",[])
            totals=report.get("account_tokens") or {}
            for q in rates:
                if q.get("window_minutes") not in (300,10080):continue
                label="5-hour allowance" if q["window_minutes"]==300 else "Weekly allowance"
                value=q["remaining_percent"]
                if type(value) not in (int,float) or not 0<=value<=100:continue
                stamp=cu.stamp(q.get("observed_utc"));reset=cu.stamp(q.get("resets_utc"))
                import time
                recent=stamp is not None and reset is not None and 0<=time.time()-stamp<=900 and reset>time.time()
                quota+='<div class="metric"><small>'+label+'</small><b>'+e(value)+'%</b><progress max="100" value="'+e(value)+'"></progress><small>'+("Recent snapshot" if recent else "Stale snapshot")+' · reset '+e(ui.local_time(q.get("resets_utc")))+'</small></div>'
            lifetime=totals.get("summary",{}).get("lifetimeTokens")
            if type(lifetime) is int and lifetime>=0:quota+=metric("Lifetime account tokens",f"{lifetime:,}","Official provider report")
        except (ValueError,TypeError,KeyError,AttributeError):quota=""
    quota_section='<div class="section-heading"><h2>Codex subscription</h2><a class="action" href="../CodexUsage/index.html">Detailed usage</a></div><div class="metric-grid">'+(quota or '<p class="note">Account snapshot unavailable. Open detailed usage.</p>')+'</div>'
    body='<main class="page"><div class="page-head"><div><div class="eyebrow">Workspace / operations</div><h1>Workspace</h1><p class="muted">Release '+e(s["canonical_version"])+' · Snapshot '+e(ui.local_time(s["generated_utc"]))+'</p></div><a class="action primary" href="../Threads/index.html">Open conversations</a></div><div class="metric-grid">'+cards+'</div>'+quota_section+'<div class="section-heading"><h2>Workspace activity</h2><span class="pill">Local records</span></div><div class="table-panel scroll"><table><thead><tr><th>Queue</th><th>Read status</th><th>Sample</th><th>States</th></tr></thead><tbody>'+states+'</tbody></table></div><div class="section-heading"><h2>Tools &amp; usage</h2></div><div class="metric-grid"><a class="metric" href="../Threads/index.html"><h3>Conversation library</h3><small>Thread history and per-model usage</small></a><a class="metric" href="../CodexUsage/index.html"><h3>Codex usage</h3><small>Account quota and recorded tokens</small></a><a class="metric" href="../NativeConsole/index.html"><h3>Native console</h3><small>Local advisory console · Open for live status</small></a></div><div class="section-heading"><h2>Reported dispatch usage</h2><span class="muted">Cost unknown</span></div><div class="table-panel scroll"><table><thead><tr><th>Token field</th><th>Reported sum</th><th>Runs reporting</th></tr></thead><tbody>'+tokens+'</tbody></table></div><p class="note">'+e(u["runs_with_reported_usage"])+' runs with usage · '+e(u["runs_without_usage"])+' without · '+e(u["invalid_receipts"])+' invalid</p><div class="section-heading"><h2>Maintenance</h2></div><div class="panel">Status: '+e(s["maintenance"]["status"])+' · Daily backup verified: '+e(s["maintenance"]["daily_verified"])+' · Today: '+e(s["maintenance"]["today"])+'</div><footer>Read-only snapshot. At most 1,000 recent records per table, not a complete ledger. Missing data is not zero.</footer></main>'
    return ui.document("Personal AI Gateway | Operations",body)

def publish(s,root=ROOT):
    folder=root/"Logs"/"GatewayDashboard"
    folder.mkdir(exist_ok=True)
    if folder.is_symlink() or folder.resolve()!=folder.absolute():raise RuntimeError("Dashboard folder identity changed")
    account=None
    p=root/"Logs"/"CodexUsage"/"snapshot.json"
    try:
        if p.is_file() and not p.is_symlink() and p.resolve()==p.absolute() and p.stat().st_size<=262144:account=json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError,ValueError):pass
    for name,value in (("snapshot.json",json.dumps(s,ensure_ascii=True,indent=2)),("index.html",render(s,account))):
        import uuid
        dest=folder/name;tmp=folder/(name+"-"+uuid.uuid4().hex+".tmp")
        if tmp.exists() or tmp.is_symlink():raise RuntimeError("Unresolved prior dashboard write")
        with tmp.open("x",encoding="utf-8") as f:f.write(value)
        tmp.replace(dest)
    return {"json":"Logs/GatewayDashboard/snapshot.json","html":"Logs/GatewayDashboard/index.html"}
if __name__=="__main__":
    import ctypes,os,sys
    from ctypes import wintypes
    sid=wintypes.DWORD()
    if sys.argv[1:] or os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin() or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0:raise SystemExit(2)
    publish(snapshot())
