"""Bounded local Codex rollout telemetry. Never reads auth/config or emits raw records."""
import json,math,os,re,time,html
from datetime import datetime,timezone
from pathlib import Path
from collections import defaultdict
ROOT=Path(__file__).resolve().parent.parent
HOME=Path.home()/".codex"
MAX_FILES=64
MAX_BYTES=128*1024*1024
FILE_CAP=32*1024*1024
LINE_CAP=2*1024*1024
FIELDS=("input_tokens","cached_input_tokens","cache_write_input_tokens","output_tokens","reasoning_output_tokens","total_tokens")
MODELS=frozenset(("gpt-6-luna","gpt-6.1-terra","gpt-6.2-sol","gpt-6.3-astra","gpt-6.2-astra"))
ID=re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
def stamp(x):
    if not isinstance(x,str) or len(x)>40:return None
    try:
        t=datetime.fromisoformat(x.replace("Z","+00:00"))
        return t.timestamp() if t.tzinfo is not None else None
    except (ValueError,OverflowError,OSError):return None
def iso(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def regular(p):
    try:return not p.is_symlink() and p.resolve()==p.absolute()
    except OSError:return False
def list_files(home):
    paths=[];limited=False
    def entries(p):
        nonlocal limited
        if not regular(p):return []
        try:
            with os.scandir(p) as it:
                out=[]
                for i,e in enumerate(it):
                    if i>=1024:limited=True;break
                    out.append(e)
            return out
        except OSError:return []
    def add(p):
        if p.name.startswith("rollout-") and p.suffix==".jsonl" and regular(p):
            try:
                s=p.stat()
                if p.is_file():paths.append((s.st_mtime,s.st_size,p))
            except OSError:pass
    for y in entries(home/"sessions"):
        if not re.fullmatch(r"[0-9]{4}",y.name) or not y.is_dir(follow_symlinks=False):continue
        for m in entries(Path(y.path)):
            if not re.fullmatch(r"[0-9]{2}",m.name) or not m.is_dir(follow_symlinks=False):continue
            for day in entries(Path(m.path)):
                if not re.fullmatch(r"[0-9]{2}",day.name) or not day.is_dir(follow_symlinks=False):continue
                for f in entries(Path(day.path)):add(Path(f.path))
    for f in entries(home/"archived_sessions"):add(Path(f.path))
    paths.sort(key=lambda row:(row[0],str(row[2])),reverse=True)
    return paths,limited
def totals(x):
    if not isinstance(x,dict):return None
    v={k:x[k] for k in FIELDS if k in x}
    if not v or any(type(n) is not int or not 0<=n<=10**13 for n in v.values()):return None
    if "input_tokens" in v and v.get("cached_input_tokens",0)>v["input_tokens"]:return None
    if "output_tokens" in v and v.get("reasoning_output_tokens",0)>v["output_tokens"]:return None
    return v
def windows(x,t,now):
    if not isinstance(x,dict) or x.get("limit_id")!="codex":return []
    out=[]
    for name in ("primary","secondary"):
        v=x.get(name)
        if not isinstance(v,dict):continue
        p=v.get("used_percent");m=v.get("window_minutes");r=v.get("resets_at")
        if type(p) not in (int,float) or not math.isfinite(p) or not 0<=p<=100:continue
        if type(m) is not int or m not in (300,10080):continue
        if type(r) is not int or not 0<r<4102444800 or t>now+60:continue
        out.append({"window_minutes":m,"used_percent":p,"remaining_percent":round(100-p,4),"observed_utc":iso(t),"resets_utc":iso(r),"fresh":now-t<=900 and r>now,"reset_passed":r<=now,"source":"recorded_codex_rate_limit"})
    return out
def scan_file(p,size,deadline,now):
    ident=None;provider=None;models=set();last=None;last_time=None;rates={};warnings=0;fork=False;regressed=False;bytes_read=0;incomplete=False
    with p.open("rb") as f:
        while bytes_read<size:
            if time.monotonic()>deadline:incomplete=True;break
            line=f.readline(min(LINE_CAP+1,size-bytes_read))
            if not line:break
            bytes_read+=len(line)
            if not line.endswith(b"\n"):
                if bytes_read<size:
                    warnings+=1
                    while bytes_read<size and not line.endswith(b"\n"):
                        if time.monotonic()>deadline:incomplete=True;break
                        line=f.readline(min(LINE_CAP+1,size-bytes_read))
                        if not line:break
                        bytes_read+=len(line)
                    if incomplete:break
                else:incomplete=True
                continue
            if len(line)>LINE_CAP:warnings+=1;continue
            # Decode locally; never return non-telemetry content.
            try:d=json.loads(line)
            except (ValueError,RecursionError):warnings+=1;continue
            if not isinstance(d,dict):continue
            q=d.get("payload")
            if not isinstance(q,dict):continue
            kind=d.get("type")
            if kind=="session_meta":
                i=q.get("id");ident=i.lower() if isinstance(i,str) and ID.fullmatch(i) else None
                provider=q.get("model_provider")
                fork=bool(q.get("forked_from_id") or q.get("parent_thread_id"))
            elif kind=="turn_context":
                m=q.get("model")
                models.add(m if isinstance(m,str) and m in MODELS else "other_or_unknown")
            elif kind=="event_msg" and q.get("type")=="token_count":
                t=stamp(d.get("timestamp"))
                if t is None or t>now+60:continue
                info=q.get("info")
                u=totals(info.get("total_token_usage")) if isinstance(info,dict) else None
                if u is not None and (last_time is None or t>=last_time):
                    if last and any(k in last and n<last[k] for k,n in u.items()):regressed=True
                    last=u;last_time=t
                for win in windows(q.get("rate_limits"),t,now):
                    k=win["window_minutes"]
                    if k not in rates or win["observed_utc"]>rates[k]["observed_utc"]:rates[k]=win
    return {"id":ident,"openai":provider=="openai","models":models,"usage":last,"usage_time":last_time,"rates":rates,"warnings":warnings,"fork":fork,"regressed":regressed,"incomplete":incomplete,"bytes":bytes_read}
def collect(home=HOME,now=None):
    now=time.time() if now is None else now
    deadline=time.monotonic()+20
    paths,listing_limited=list_files(home)
    remaining=MAX_BYTES;records={};rate={};skipped=0;warnings=0;scanned=0;duplicates=0;partial=listing_limited
    for _,size,p in paths[:MAX_FILES]:
        if size>FILE_CAP or size>remaining or time.monotonic()>deadline:skipped+=1;partial=True;continue
        try:a=scan_file(p,size,deadline,now)
        except OSError:skipped+=1;partial=True;continue
        remaining-=a["bytes"];scanned+=1;warnings+=a["warnings"]
        if a["incomplete"]:partial=True
        if not a["openai"] or a["id"] is None:continue
        for k,v in a["rates"].items():
            if k not in rate or v["observed_utc"]>rate[k]["observed_utc"]:rate[k]=v
        i=a["id"];old=records.get(i)
        if old:duplicates+=1
        if old is None or (a["usage_time"] or 0)>(old["usage_time"] or 0):records[i]=a
    groups={};overall={k:{"sum":None,"sessions":0} for k in FIELDS};excluded=0
    for a in records.values():
        if not a["usage"] or a["fork"] or a["regressed"]:excluded+=1;continue
        models=a["models"]
        label=next(iter(models)) if len(models)==1 and not a["warnings"] and not a["incomplete"] else "mixed_or_unknown"
        g=groups.setdefault(label,{"sessions":0,"fields":{}});g["sessions"]+=1
        for k,n in a["usage"].items():
            for dest in (overall[k],g["fields"].setdefault(k,{"sum":None,"sessions":0})):
                dest["sum"]=(dest["sum"] or 0)+n;dest["sessions"]+=1
    return {"schema":"codex-local-usage-v1","generated_utc":iso(now),"source":"local_openai_codex_rollout_token_count","account_scope_verified":False,"live_account_query":False,"rate_limits":[rate[k] for k in sorted(rate)],"coverage":{"discovered_files":len(paths),"scanned_files":scanned,"skipped_files":skipped+max(0,len(paths)-MAX_FILES),"partial":partial or len(paths)>MAX_FILES or warnings>0,"duplicate_session_files":duplicates,"distinct_sessions":len(records),"excluded_usage_sessions":excluded,"parse_warnings":warnings,"bytes_read":MAX_BYTES-remaining},"totals":overall,"by_session_model_group":groups,"cost":None,"notes":"Latest reported cumulative session counters, not billed/account totals; mixed sessions not attributed to one model; fork/import history may overlap; compressed or other-device records not included. Quota snapshots are historical, not live account queries."}
def attach_account(s,root=ROOT,now=None):
    """Use only validated numeric/date fields from the separate local read receipt."""
    now=time.time() if now is None else now
    report={"status":"unavailable","rate_limits":[],"account_tokens":None,"fresh":False}
    p=root/"Logs"/"CodexUsage"/"account.json"
    try:
        if not regular(p) or p.stat().st_size>65536:raise ValueError()
        a=json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(a,dict) or a.get("status")!="ok" or a.get("source")!="installed_codex_app_server_current_login" or a.get("model_requests")!=0 or a.get("owned_process_exited") is not True:raise ValueError()
        t=stamp(a.get("observed_utc"))
        if t is None or t>now+60:raise ValueError()
        rates={}
        for v in a.get("rate_limits",[]):
            if not isinstance(v,dict):continue
            m=v.get("window_minutes");used=v.get("used_percent");reset=stamp(v.get("resets_utc"))
            if type(m) is not int or m not in (300,10080) or type(used) not in (int,float) or not math.isfinite(used) or not 0<=used<=100 or reset is None or not 0<reset<4102444800:continue
            rates[m]={"window_minutes":m,"used_percent":used,"remaining_percent":round(100-used,4),"observed_utc":iso(t),"resets_utc":iso(reset),"fresh":now-t<=900 and reset>now,"reset_passed":reset<=now,"source":"official_codex_account_rateLimits_read"}
        if not rates:raise ValueError()
        data=a.get("account_tokens");account=None
        if isinstance(data,dict):
            def valid(n):return type(n) is int and 0<=n<=10**15
            from datetime import date
            summary=data.get("summary")
            summary={k:summary[k] for k in ("lifetimeTokens","peakDailyTokens") if isinstance(summary,dict) and valid(summary.get(k))}
            daily={}
            raw=data.get("daily")
            if isinstance(raw,list):
                for item in raw[:30]:
                    if not isinstance(item,dict) or not valid(item.get("tokens")):continue
                    d=item.get("date")
                    try:
                        if not isinstance(d,str) or date.fromisoformat(d).isoformat()!=d:continue
                    except ValueError:continue
                    if d in daily and daily[d]!=item["tokens"]:raise ValueError()
                    daily[d]=item["tokens"]
            account={"summary":summary,"daily":[{"date":k,"tokens":daily[k]} for k in sorted(daily)],"daily_truncated":data.get("daily_truncated") is True}
        report={"status":"ok","observed_utc":iso(t),"rate_limits":[rates[k] for k in sorted(rates)],"account_tokens":account,"fresh":set(rates)=={300,10080} and all(v["fresh"] for v in rates.values()),"source":"installed_codex_app_server_current_login","note":"Last successful read of the installed CLI login, not guaranteed to match all local logs. Provider daily activity may lag."}
    except (OSError,ValueError,TypeError,OverflowError,RecursionError):pass
    return {**s,"official_account":report}
def compact_usage(account,now=None):
    """Compact account-only summary; missing dates never mean zero."""
    from datetime import date,timedelta
    import ui_theme as ui
    now=time.time() if now is None else now
    today=datetime.fromtimestamp(now,timezone.utc).date()
    first=today-timedelta(days=6)
    a=account if isinstance(account,dict) else {}
    data=a.get("account_tokens") or {}
    daily={}
    for row in data.get("daily",[]):
        try:
            d=date.fromisoformat(row["date"]);v=row["tokens"]
            if type(v) is int and v>=0 and first<=d<=today:daily[d]=v
        except (KeyError,ValueError,TypeError):continue
    def amount(v):
        if v is None:return "Unknown"
        return f"{v/1000000:.2f}M" if v>=1000000 else f"{v:,}"
    day=daily.get(today);week=sum(daily.values()) if daily else None
    e=ui.E
    out='<div class="compact-account"><div class="group">Account usage</div><div class="quota-row"><span>Today (UTC date)</span><b>'+e(amount(day))+'</b></div><div class="quota-row"><span>Last 7 days</span><b>'+e(amount(week))+'</b></div><small>'+str(len(daily))+'/7 reported dates · tokens</small>'
    for q in a.get("rate_limits",[]):
        if q.get("window_minutes") not in (300,10080):continue
        label="5h remaining" if q["window_minutes"]==300 else "Weekly remaining"
        v=q.get("remaining_percent")
        if type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=100:continue
        observed=stamp(q.get("observed_utc"));reset=stamp(q.get("resets_utc"))
        fresh=observed is not None and reset is not None and 0<=now-observed<=900 and reset>now
        out+='<div class="quota-row"><span>'+label+'</span><b>'+e(v)+'%</b></div><div class="quota-track"><i style="width:'+str(v)+'%"></i></div><small>'+("Recent" if fresh else "Stale")+' · reset '+e(ui.local_time(q.get("resets_utc")))+'</small>'
    return out+'<small class="usage-stamp">Provider snapshot '+e(ui.local_time(a.get("observed_utc")))+' · may lag</small></div>'

def render(s):
    import ui_theme as ui
    e=ui.E
    def number(v):return "Unknown" if v is None else f"{v:,}"
    account=s.get("official_account",{});official=account.get("status")=="ok"
    source=account["rate_limits"] if official else s["rate_limits"]
    cards=""
    for r in source:
        label="5-hour allowance" if r["window_minutes"]==300 else "Weekly allowance"
        cards+=f'<div class="metric"><small>{label}</small><b>{e(r["remaining_percent"])}%</b><progress max="100" value="{e(r["remaining_percent"])}"></progress><small>{"Recent" if r["fresh"] else "Stale / reset passed"}</small><small>Observed {e(ui.local_time(r["observed_utc"]))}</small><small>Reset {e(ui.local_time(r["resets_utc"]))}</small></div>'
    data=account.get("account_tokens") if official else None
    daily=""
    if isinstance(data,dict):
        summary=data["summary"]
        cards+='<div class="metric"><small>Lifetime account tokens</small><b>'+e(number(summary.get("lifetimeTokens")))+'</b><small>Peak daily: '+e(number(summary.get("peakDailyTokens")))+'</small></div>'
        raw=data["daily"];largest=max([1]+[x["tokens"] for x in raw])
        daily='<div class="section-heading"><h2>Daily account activity</h2><span class="muted">Provider-reported</span></div><div class="panel">'+''.join('<div class="daily"><span>'+e(x["date"])+'</span><div class="bar"><i style="width:'+str(round(x["tokens"]/largest*100,2))+'%"></i></div><b>'+e(number(x["tokens"]))+'</b></div>' for x in raw)+'</div><p class="note">Missing dates are unknown. Account activity may lag.</p>'
    rows="".join("<tr><th>"+e(k.replace("_"," ").title())+"</th><td>"+e(number(v["sum"]))+"</td><td>"+e(v["sessions"])+"</td></tr>" for k,v in s["totals"].items())
    groups="".join("<tr><th>"+e(k)+"</th><td>"+e(v["sessions"])+"</td><td>"+e(number(v["fields"].get("total_tokens",{}).get("sum")))+"</td></tr>" for k,v in sorted(s["by_session_model_group"].items()))
    c=s["coverage"]
    body='<main class="page"><div class="page-head"><div><div class="eyebrow">Workspace / usage</div><h1>Codex usage</h1><p class="muted">'+("Official account snapshot" if official else "Recorded local quota snapshot")+' · '+e(ui.local_time(s["generated_utc"]))+'</p></div><a class="action" href="../Threads/index.html">Per-thread usage</a></div><div class="metric-grid">'+(cards or '<p class="note">No recorded quota snapshots available.</p>')+'</div>'+daily+'<div class="section-heading"><h2>Local session counters</h2><span class="muted">Scanned '+e(c["scanned_files"])+' / '+e(c["discovered_files"])+' files</span></div><div class="table-panel scroll"><table><tr><th>Field</th><th>Reported sum</th><th>Sessions reporting</th></tr>'+rows+'</table></div><div class="section-heading"><h2>Session model groups</h2></div><div class="table-panel scroll"><table><tr><th>Group</th><th>Sessions</th><th>Total tokens</th></tr>'+groups+'</table></div><p class="note">'+e(s["notes"])+'</p><footer>Cost unknown. Account and local counters are separate. No inference is triggered by this page.</footer></main>'
    return ui.document("Codex usage monitor",body,".daily{display:grid;grid-template-columns:95px minmax(0,1fr) 105px;gap:14px;align-items:center;padding:8px 0;font-size:12px;font-variant-numeric:tabular-nums}.daily b{text-align:right}.bar{background:#393342;height:9px;border-radius:5px}.bar i{display:block;height:100%;background:#aa96d6;border-radius:5px}")

def publish(s,root=ROOT):
    p=root/"Logs"/"CodexUsage"
    p.mkdir(exist_ok=True)
    if not regular(p):raise RuntimeError("Output folder identity changed")
    for name,value in (("snapshot.json",json.dumps(s,indent=2)),("index.html",render(s))):
        import uuid
        tmp=p/(name+"-"+uuid.uuid4().hex+".tmp")
        with tmp.open("x",encoding="utf-8") as f:f.write(value)
        tmp.replace(p/name)
def guard():
    import ctypes
    from ctypes import wintypes
    sid=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin() or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0:raise RuntimeError("Limited interactive user required")
if __name__=="__main__":
    import sys
    guard()
    if sys.argv[1:]:raise SystemExit(2)
    publish(attach_account(collect()))
