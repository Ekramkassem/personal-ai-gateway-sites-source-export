"""Local, read-only BRAIN/Gateway thread viewer; explicit response-level usage only."""
import html,json,os,re,time,uuid
from datetime import datetime,timezone
from pathlib import Path
from collections import defaultdict
import codex_usage as u
ROOT=u.ROOT
BRAIN=Path(r"C:/Users/YOSIF/Documents/ChatGPT/NT8 scalping brain/Brain-Studio-Recovery")
SOURCE="01a268b4-39a2-78b2-aa3d-faabb627ad05"
FORK="01a26f2f-2fd1-7c00-bbc5-d5867448efea"
MAX_FILES=96
MAX_BYTES=192*1024*1024
FILE_CAP=48*1024*1024
LINE_CAP=4*1024*1024
MAX_MESSAGES=1600
MAX_CHARS=40000
MAX_RECORDS=12000
PAGE_SIZE=60
FIELDS=u.FIELDS
def ident(v):
    return v.lower() if isinstance(v,str) and u.ID.fullmatch(v) else None
def model(v):
    return v if isinstance(v,str) and re.fullmatch(r"gpt-[a-z0-9.-]{1,48}",v) else "other_or_unknown"
def key(v):
    return v if isinstance(v,str) and 0<len(v)<=512 and re.fullmatch(r"[A-Za-z0-9_.:%-]+",v) else None
def project(cwd,roots):
    if not isinstance(cwd,str) or len(cwd)>2048:return None
    try:
        p=Path(cwd).resolve()
        for label,root in roots:
            if p.is_relative_to(root.resolve()):return label
    except (OSError,ValueError):pass
    return None
def decode(line):
    try:d=json.loads(line)
    except (ValueError,RecursionError):return None
    return d if isinstance(d,dict) and isinstance(d.get("payload"),dict) else None
def read_meta(p,roots):
    if not u.regular(p):return None
    with p.open("rb") as f:line=f.readline(LINE_CAP+1)
    if len(line)>LINE_CAP or not line.endswith(b"\n"):return None
    d=decode(line)
    if not d or d.get("type")!="session_meta":return None
    q=d["payload"];i=ident(q.get("id"));pr=project(q.get("cwd"),roots)
    if not i or not pr or q.get("model_provider")!="openai":return None
    base=q.get("history_base");parent=ident(q.get("forked_from_id"))
    cutoff=None
    if isinstance(base,dict) and ident(base.get("thread_id"))==parent and parent:
        x=base.get("end_byte_offset")
        if type(x) is int and 0<x<=FILE_CAP:cutoff=x
    return {"id":i,"project":pr,"parent":parent,"cutoff":cutoff,"created":u.stamp(q.get("timestamp")),"origin":"T3" if q.get("originator")=="T3 Code" and not parent else "Codex fork" if parent else "Codex"}
def scan(p,size,meta,deadline):
    messages=[];records=[];contexts={};items=set();turns=set();warnings=0;partial=False;read=0;updated=meta["created"] or 0;latest_model=None;last=None
    with p.open("rb") as f:
        while read<size:
            if time.monotonic()>deadline:partial=True;break
            line=f.readline(min(LINE_CAP+1,size-read))
            if not line:partial=True;break
            read+=len(line)
            if not line.endswith(b"\n"):
                warnings+=1;partial=True
                while read<size and not line.endswith(b"\n"):
                    if time.monotonic()>deadline:break
                    line=f.readline(min(LINE_CAP+1,size-read))
                    if not line:break
                    read+=len(line)
                continue
            if len(line)>LINE_CAP:warnings+=1;partial=True;continue
            d=decode(line)
            if not d:warnings+=1;continue
            q=d["payload"];k=d.get("type");t=u.stamp(d.get("timestamp"))
            if t is not None:updated=max(updated,t)
            if k=="turn_context":
                turn=key(q.get("turn_id"));m=model(q.get("model"));latest_model=m
                if turn:contexts.setdefault(turn,set()).add(m);turns.add(turn)
            elif k=="event_msg" and q.get("type")=="item_completed":
                item=q.get("item")
                if not isinstance(item,dict) or item.get("type") not in ("UserMessage","AgentMessage"):continue
                if ident(q.get("thread_id"))!=meta["id"]:warnings+=1;continue
                tid=key(q.get("turn_id"));iid=key(item.get("id"))
                if not tid or not iid:warnings+=1;continue
                if (tid,iid) in items:continue
                items.add((tid,iid));turns.add(tid)
                content=item.get("content",[])
                txt="\n".join(x["text"] for x in content if isinstance(x,dict) and isinstance(x.get("text"),str) and x.get("type") in ("Text","text","input_text","output_text")) if isinstance(content,list) else ""
                if not txt and isinstance(item.get("text"),str):txt=item["text"]
                if not txt:txt="[Non-text message omitted]"
                if len(messages)>=MAX_MESSAGES:partial=True;continue
                messages.append({"role":"user" if item["type"]=="UserMessage" else "assistant","text":txt[:MAX_CHARS],"truncated":len(txt)>MAX_CHARS,"turn":tid,"utc":u.iso(t) if t is not None else None,"offset":read})
            elif k=="token_usage_record":
                if ident(q.get("thread_id"))!=meta["id"]:warnings+=1;continue
                rid=key(q.get("response_id"));tid=key(q.get("turn_id"));v=u.totals(q.get("usage"))
                if not rid or not tid or not v or not {"input_tokens","output_tokens","total_tokens"}<=set(v) or v["input_tokens"]+v["output_tokens"]!=v["total_tokens"]:
                    warnings+=1;continue
                if len(records)>=MAX_RECORDS:partial=True;continue
                records.append({"response":rid,"turn":tid,"model":model(q.get("model")),"usage":v,"offset":read});turns.add(tid)
            elif k=="event_msg" and q.get("type")=="thread_settings_applied":
                # No inference attribution from settings alone.
                pass
    return {**meta,"messages":messages,"records":records,"contexts":contexts,"turns":len(turns),"latest_model":latest_model,"updated":updated,"bytes":read,"file_size":size,"partial":partial or warnings>0,"warnings":warnings}
def sum_records(records):
    by={}
    for a in records:
        x=by.setdefault(a["model"],{"responses":0,"fields":{}})
        x["responses"]+=1
        for k,n in a["usage"].items():
            f=x["fields"].setdefault(k,{"sum":0,"reported_responses":0})
            f["sum"]+=n;f["reported_responses"]+=1
    return by
def unique_records(threads):
    seen={};conflicts=set();duplicates=0
    for t in sorted(threads,key=lambda x:x["id"]):
        for r in t["records"]:
            ident_=r["response"];v=(r["model"],r["usage"],r["turn"],t["id"])
            old=seen.get(ident_)
            if old:
                duplicates+=1
                if old!=v:conflicts.add(ident_)
            else:seen[ident_]=v
    accepted=set()
    for t in sorted(threads,key=lambda x:x["id"]):
        keep=[]
        for r in t["records"]:
            rid=r["response"]
            if rid in conflicts or rid in accepted:continue
            accepted.add(rid);keep.append(r)
        t["records"]=keep
    return duplicates,len(conflicts)
def inherited(t,by,visited=None):
    visited=set() if visited is None else set(visited)
    if t["id"] in visited or len(visited)>4:return [],[],False
    if not t["parent"]:return [],[],True
    visited.add(t["id"]);p=by.get(t["parent"]);end=t["cutoff"]
    if not p or end is None or p["bytes"]<end:return [],[],False
    a,b,ok=inherited(p,by,visited)
    # Parent records after the fork boundary never appear as inherited history.
    return a+[dict(x,inherited=True) for x in p["messages"] if x["offset"]<=end],b+[x for x in p["records"] if x["offset"]<=end],ok and not p["partial"]
def default_roots(home=u.HOME):
    # T3 scratch/worktrees live outside the project folder; retain their response telemetry too.
    t3=home.parent/".t3"
    return [("BRAIN",BRAIN),("Gateway",ROOT),("T3 worktrees",t3/"worktrees"),("T3 scratch",t3/"scratch"),("T3 project",Path.home()/"Documents"/"Default Project"/"NT8 BRAIN"/"New folder (9)")]
def collect(home=u.HOME,roots=None):
    roots=roots or default_roots(home)
    paths,limited=u.list_files(home)
    deadline=time.monotonic()+25;budget=MAX_BYTES;selected={};skipped=0;scanned=0;matched=0;duplicates=0;warnings=0;partial=limited or len(paths)>MAX_FILES
    for _,size,p in paths[:MAX_FILES]:
        if time.monotonic()>deadline:partial=True;break
        try:meta=read_meta(p,roots)
        except OSError:partial=True;continue
        if not meta:continue
        matched+=1
        if size>FILE_CAP or size>budget:skipped+=1;partial=True;continue
        if meta["id"] in selected:duplicates+=1;continue
        try:t=scan(p,size,meta,deadline)
        except OSError:skipped+=1;partial=True;continue
        selected[t["id"]]=t;budget-=t["bytes"];scanned+=1;warnings+=t["warnings"];partial=partial or t["partial"]
    threads=sorted(selected.values(),key=lambda t:(t["updated"],t["id"]),reverse=True)
    dup_records,conflicts=unique_records(threads)
    for t in threads:
        a,b,ok=inherited(t,selected)
        t["inherited_messages"]=a;t["inherited_records"]=b;t["inheritance_complete"]=ok
        t["usage"]=sum_records(t["records"]);t["inherited_usage"]=sum_records(b)
        if t["parent"] and not ok:partial=True
    return {"schema":"gateway-threads-v1","generated_utc":u.iso(time.time()),"threads":threads,"by_model":sum_records(r for t in threads for r in t["records"]),"coverage":{"discovered_files":len(paths),"scoped_files":matched,"scanned_files":scanned,"skipped_scoped_files":skipped,"duplicate_session_files":duplicates,"duplicate_usage_records":dup_records,"conflicting_response_ids":conflicts,"parse_warnings":warnings,"partial":partial or conflicts>0,"bytes_read":MAX_BYTES-budget}}
def summary(s):
    return {"schema":s["schema"],"generated_utc":s["generated_utc"],"coverage":s["coverage"],"by_model":s["by_model"],"threads":[{"id":t["id"],"title":label(t),"project":t["project"],"origin":t["origin"],"parent":t["parent"],"messages":len(t["messages"]),"inherited_messages":len(t["inherited_messages"]),"turns":t["turns"],"updated_utc":u.iso(t["updated"]),"usage":t["usage"],"inherited_usage":t["inherited_usage"],"partial":t["partial"],"inheritance_complete":t["inheritance_complete"],"native_ids":sorted(set(v for v in t.get("native_ids",[]) if ident(v)))} for t in s["threads"]],"billing_cost":None,"source":"local response-level token_usage_record; no token inference, no API calls"}
E=lambda x:html.escape(str(x),quote=True)
def n(x):return "Unknown" if x is None else f"{x:,}"
def label(t):
    if t.get("title"):return t["title"]
    return "Astra 6.3 supervisor — Native fork" if t["id"]==FORK else "BRAIN supervisor — original T3" if t["id"]==SOURCE else t["project"]+" · "+t["origin"]+" · "+t["id"][:8]
def table(groups):
    if not groups:return "<p class=muted>No response-level usage records. Unknown, not zero.</p>"
    rows=""
    for m,g in sorted(groups.items(),key=lambda x:-x[1]["fields"].get("total_tokens",{}).get("sum",0)):
        def field(k):
            f=g["fields"].get(k)
            return n(f["sum"]) + (f' ({f["reported_responses"]}/{g["responses"]})' if f["reported_responses"]!=g["responses"] else "") if f else "Unknown"
        rows+="<tr><th>"+E(m)+"</th><td>"+n(g["responses"])+"</td>"+"".join("<td>"+E(field(k))+"</td>" for k in ("input_tokens","cached_input_tokens","output_tokens","reasoning_output_tokens","total_tokens"))+"</tr>"
    return '<div class="scroll"><table><thead><tr><th>Recorded model</th><th>Responses</th><th>Input</th><th>Cached input</th><th>Output</th><th>Reasoning</th><th>Total</th></tr></thead><tbody>'+rows+"</tbody></table></div>"
import ui_theme as ui
def shell(title,sidebar,body):
    return ui.document(title,'<div class="layout"><aside class="sidebar">'+sidebar+'</aside><main class="workspace">'+body+'</main></div>',ui.THREAD,script=True)
def pages(t):return max(1,(len(t["inherited_messages"])+len(t["messages"])+PAGE_SIZE-1)//PAGE_SIZE)
def filename(t,page):return t["id"]+"-"+str(page)+".html"
def shortdate(t):
    return ui.local_time(u.iso(t["updated"]))
def sidebar(s,prefix="",active=None,index_href="index.html"):
    out='<div class="brand">Chats <span class="muted">· local</span></div><input class="search" id="thread-search" type="search" placeholder="Search conversations" aria-label="Search conversations"><div class="thread-list"><a class="thread-link '+("active" if active is None else "")+'" href="'+E(index_href)+'"><span class="thread-title">All conversations</span><small>Usage across models</small></a>'
    projects={}
    for t in s["threads"]:projects.setdefault(t["project"],[]).append(t)
    for name,group in sorted(projects.items()):
        out+='<section class="thread-group"><div class="group">'+E(name)+'</div>'
        for t in group:
            count=len(t["messages"])+len(t["inherited_messages"])
            out+='<a class="thread-link '+("active" if t["id"]==active else "")+'" href="'+E(prefix+filename(t,pages(t)))+'"><span class="thread-title" title="'+E(label(t))+'">'+E(label(t))+'</span><small>'+E(shortdate(t))+' · '+str(count)+' messages</small></a>'
        out+='</section>'
    back="../" if active is None else "../../"
    return out+'</div><div class="side-foot">'+u.compact_usage(s.get("account_summary",{}))+'<a class="action" href="'+back+'NativeConsole/index.html">＋ New / continue</a><a href="'+back+('Threads/index.html">Native history' if s.get("folder_name")=="T3Catalog" else 'T3Catalog/index.html">T3 conversations')+'</a><a href="'+back+'GatewayDashboard/index.html">Workspace &amp; usage</a></div>'
def model_total(groups):
    return sum(x["fields"].get("total_tokens",{}).get("sum",0) for x in groups.values())
def model_bars(groups):
    if not groups:return '<p class="muted">No response-level usage records. Unknown, not zero.</p>'
    total=max(1,model_total(groups));out=''
    for name,g in sorted(groups.items(),key=lambda x:-x[1]["fields"].get("total_tokens",{}).get("sum",0)):
        value=g["fields"].get("total_tokens",{}).get("sum",0)
        out+='<div class="model-line"><div class="row"><span>'+E(name)+'</span><b>'+n(value)+'</b></div><div class="track"><i style="width:'+str(round(value/total*100,2))+'%"></i></div><small>'+n(g["responses"])+' responses</small></div>'
    return out
def overview(s,prefix):
    c=s["coverage"];total=model_total(s["by_model"]);count=len(s["threads"])
    body='<header class="chat-top"><div><span class="crumb">Workspace / </span><b>All conversations</b></div><span class="pill"><span class="dot"></span> Local history</span></header><div class="dashboard-content"><div class="page"><div class="page-head"><div><div class="eyebrow">Workspace</div><h1>Conversation library</h1><p class="muted">Local conversations · '+E(ui.local_time(s["generated_utc"]))+'</p></div></div><div class="metric-grid"><div class="metric"><small>Conversations</small><b>'+str(count)+'</b></div><div class="metric"><small>Recorded model tokens</small><b>'+E(n(total) if s["by_model"] else "Unknown")+'</b></div><div class="metric"><small>Source coverage</small><b>'+("Partial" if c["partial"] else "Scoped")+'</b><small>'+str(c["scanned_files"])+' files scanned</small></div></div><div class="section-heading"><h2>Model breakdown</h2><span class="muted">Response-level records</span></div><div class="panel">'+model_bars(s["by_model"])+'</div><div class="section-heading"><h2>Token details</h2></div><div class="table-panel">'+table(s["by_model"])+'</div><footer>Inherited history is never billed again in these totals. Cached and reasoning tokens are subsets, not additional tokens. Missing usage is unknown. Select a conversation to read its history.</footer></div></div>'
    return shell("Threads | Gateway",sidebar(s,prefix,index_href="index.html"),body)
def thread_page(s,t,page):
    allmsg=t["inherited_messages"]+t["messages"];turns=defaultdict(list);hist=defaultdict(list)
    for a in t["records"]:turns[a["turn"]].append(a)
    for a in t["inherited_records"]:hist[a["turn"]].append(a)
    incomplete=t["partial"] or not t["inheritance_complete"]
    header='<header class="chat-top"><div class="crumb">'+E(t["project"])+' / <b>'+E(label(t))+'</b></div><span class="pill">'+("Partial history" if incomplete else "Local history")+'</span></header>'
    links='<nav class="pagination" aria-label="Conversation pages">'+''.join('<a class="'+("current" if p==page else "")+'" href="'+E(filename(t,p))+'">'+str(p)+'</a>' for p in range(1,pages(t)+1))+'<span class="thread-count">'+str(len(allmsg))+' messages</span></nav>'
    body=header+'<div class="chat-body"><section class="conversation"><div class="reading">'+links
    seen=set();chunk=allmsg[(page-1)*PAGE_SIZE:page*PAGE_SIZE]
    last_user=max((i for i,x in enumerate(chunk) if x["role"]=="user"),default=-1)
    for i,x in enumerate(chunk):
        inherited_=x.get("inherited",False);k=(inherited_,x["turn"])
        records=(hist if inherited_ else turns).get(x["turn"],[]);groups=sum_records(records)
        if k not in seen:
            seen.add(k)
            desc=", ".join(m+": "+n(g["fields"].get("total_tokens",{}).get("sum")) for m,g in sorted(groups.items())) or "No response-level usage reported"
            body+='<div class="turn">'+E(("Inherited · " if inherited_ else "")+desc)+'</div>'
        who="You" if x["role"]=="user" else "Assistant"
        avatar="Y" if x["role"]=="user" else "AI"
        stamp=ui.local_time(x["utc"])
        anchor=' data-latest="1"' if page==pages(t) and i==(last_user if last_user>=0 else max(0,len(chunk)-1)) else ''
        body+='<article class="message '+E(x["role"])+'"'+anchor+'><div class="role"><span class="avatar">'+avatar+'</span>'+who+'<span class="meta">'+E(stamp)+(" · inherited" if inherited_ else "")+'</span></div>'+ui.rich(x["text"])+('<p class="note">Message truncated at local display limit.</p>' if x["truncated"] else '')+'</article>'
    if not chunk:body+='<p class="empty">No visible messages recorded in this conversation.</p>'
    body+=links+'</div></section><aside class="inspector"><div class="eyebrow">Thread details</div><div class="token-card"><small>Own recorded tokens</small><b>'+E(n(model_total(t["usage"])) if t["usage"] else "Unknown")+'</b></div><div class="token-card"><small>Messages</small><b>'+str(len(allmsg))+'</b><small>'+str(len(t["messages"]))+' own / '+str(len(t["inherited_messages"]))+' inherited</small></div><div class="section-heading"><h2>Models</h2></div>'+model_bars(t["usage"])
    if t["parent"]:body+='<div class="section-heading"><h2>Inherited usage</h2></div><p class="muted">Not new consumption.</p>'+model_bars(t["inherited_usage"])
    body+='<p class="note">Token totals are recorded consumption, not cost or subscription quota.</p></aside></div><div class="composer-wrap"><div class="composer"><div><strong>Continue if linked</strong><p>Only verified local context is selected automatically; other conversations require explicit selection.</p></div><a class="action primary" href="../../NativeConsole/index.html">Open composer</a></div></div>'
    return shell(label(t),sidebar(s,active=t["id"],index_href="../index.html"),body)
def publish(s,root=ROOT,folder_name="Threads"):
    if folder_name not in ("Threads","T3Catalog"):raise ValueError("Output scope")
    s={**s,"folder_name":folder_name,"account_summary":s.get("account_summary") or u.attach_account({},root).get("official_account",{})}
    folder=root/"Logs"/folder_name;folder.mkdir(exist_ok=True)
    if not u.regular(folder):raise RuntimeError("Output folder identity changed")
    generation="snapshot-"+uuid.uuid4().hex;stage=folder/generation;stage.mkdir()
    for t in s["threads"]:
        for page in range(1,pages(t)+1):
            with (stage/filename(t,page)).open("x",encoding="utf-8") as f:f.write(thread_page(s,t,page))
    data=summary(s)
    for name,value in (("snapshot.json",json.dumps(data,ensure_ascii=True,indent=2)),("index.html",overview(s,generation+"/"))):
        temp=folder/(name+"-"+uuid.uuid4().hex+".tmp")
        with temp.open("x",encoding="utf-8") as f:f.write(value)
        temp.replace(folder/name)
    return {"index":"Logs/"+folder_name+"/index.html","generation":generation,"pages":sum(pages(t) for t in s["threads"]),"threads":len(s["threads"])}
if __name__=="__main__":
    import sys
    u.guard()
    if sys.argv[1:]:raise SystemExit(2)
    publish(collect())
