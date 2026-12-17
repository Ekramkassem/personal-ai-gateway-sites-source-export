"""Isolated native code proposal and exact request recovery.

The model generates replacement source through a read-only Codex session; the
limited-user caller applies it only through the staged CAS API. No arbitrary
commands, provider write privileges, automatic production merge, or retries.
"""
import hashlib,json
from pathlib import Path
import native_turn as nt
import native_console as n
import code_collaboration as coll

MAX_SOURCE=48000
MAX_ANSWER=180000
TERMINAL={"completed","failed","interrupted"}

def prompt(request_id,task,path,base_sha,source):
    coll.ident(request_id);coll.rel(path);coll.digest(base_sha)
    if not isinstance(task,str) or not task.strip() or len(task)>3000 or "\x00" in task:raise ValueError("Task budget")
    if not isinstance(source,str) or len(source.encode("utf-8"))>MAX_SOURCE or "\x00" in source:raise ValueError("Source budget")
    if hashlib.sha256(source.encode("utf-8")).hexdigest()!=base_sha:raise ValueError("Base digest mismatch")
    return ("Gateway isolated code proposal. Request identity: "+request_id+
            "\nDo not use tools, commands, files, network, credentials or subagents. Work only from the supplied source. Return one JSON object with exactly path, base_sha256, source (the complete replacement file, not a diff). No markdown. Do not execute or deploy the code."
            +"\nPath: "+path+"\nBase SHA256: "+base_sha+"\nTask: "+task+"\nSource JSON:\n"+json.dumps(source,ensure_ascii=False))

def user_text(item):
    if not isinstance(item,dict) or item.get("type")!="userMessage":return None
    content=item.get("content")
    if not isinstance(content,list) or not content:return None
    if any(not isinstance(x,dict) or x.get("type")!="text" or not isinstance(x.get("text"),str) for x in content):return None
    return "".join(x["text"] for x in content)

def recover_exact(thread,thread_id,cwd,expected_prompt,known_turn=None,partial=""):
    """No guess by time, newest turn, or model; require one exact persisted input."""
    if not n.uuid_id(thread_id) or thread_id==n.ORIGINAL or not isinstance(thread,dict) or thread.get("id")!=thread_id:return None
    if thread.get("status",{}).get("type") not in ("idle","notLoaded"):return None
    if not isinstance(thread.get("cwd"),str) or Path(thread["cwd"]).resolve()!=Path(cwd).resolve():return None
    turns=thread.get("turns")
    if not isinstance(turns,list):return None
    matches=[]
    for turn in turns:
        if not isinstance(turn,dict) or not isinstance(turn.get("items"),list):return None
        users=[user_text(x) for x in turn["items"] if isinstance(x,dict) and x.get("type")=="userMessage"]
        if expected_prompt in users:matches.append(turn)
    if len(matches)!=1:return None
    t=matches[0];tid=t.get("id");state=t.get("status")
    if not n.uuid_id(tid) or known_turn is not None and tid!=known_turn or state not in TERMINAL:return None
    if sum(user_text(x)==expected_prompt for x in t["items"])!=1:return None
    answer="\n\n".join(x["text"] for x in t["items"] if isinstance(x,dict) and x.get("type")=="agentMessage" and isinstance(x.get("text"),str))
    if len(answer)>MAX_ANSWER or len(partial)>MAX_ANSWER:raise ValueError("Answer budget exceeded; preserve provider artifact")
    marker=False
    if partial and (not answer or partial.startswith(answer) and len(partial)>len(answer)):
        if state=="completed":return None
        answer=partial;marker=True
    return {"thread":thread_id,"turn":tid,"state":state,"answer":answer,"partial_preserved":marker}

def decode_proposal(answer,path,base_sha):
    if not isinstance(answer,str) or len(answer)>MAX_ANSWER:raise ValueError("Proposal budget")
    def unique(pairs):
        d={}
        for k,v in pairs:
            if k in d:raise ValueError("Duplicate JSON key")
            d[k]=v
        return d
    d=json.loads(answer,object_pairs_hook=unique)
    if not isinstance(d,dict) or set(d)!={"path","base_sha256","source"} or d["path"]!=path or d["base_sha256"]!=base_sha:raise ValueError("Proposal identity mismatch")
    coll.rel(path);coll.digest(base_sha)
    if not isinstance(d["source"],str) or "\x00" in d["source"]:raise ValueError("Invalid source")
    raw=d["source"].encode("utf-8")
    if len(raw)>MAX_SOURCE:raise ValueError("Replacement budget")
    if Path(path).suffix.lower()==".py":compile(raw,path,"exec",dont_inherit=True)
    return raw

def publish(store,workspace,path,base_sha,answer):
    raw=decode_proposal(answer,path,base_sha);h=hashlib.sha256(raw).hexdigest()
    for offset in range(0,len(raw),coll.CHUNK):store.put(h,offset,raw[offset:offset+coll.CHUNK])
    store.seal(h,len(raw))
    result=store.apply(workspace,path,base_sha,h)
    return {**result,"artifact":h,"bytes":len(raw)}

def open_isolated(rpc,cmd,cwd):
    cwd=coll.safe(cwd,True)
    r=rpc.request("thread/start",{"model":cmd["model"],"modelProvider":"openai","cwd":str(cwd),"sandbox":"read-only","approvalPolicy":"never","serviceTier":None})
    t=r.get("thread",{});tid=t.get("id");sandbox=r.get("sandbox",{})
    if not n.uuid_id(tid) or tid in (n.ORIGINAL,n.FORK) or Path(t.get("cwd","")).resolve()!=cwd.resolve():raise nt.RPCError("Thread identity mismatch")
    if r.get("model")!=cmd["model"] or r.get("modelProvider")!="openai" or r.get("approvalPolicy")!="never" or not isinstance(sandbox,dict) or sandbox.get("type")!="readOnly" or sandbox.get("networkAccess") is not False or r.get("serviceTier") not in (None,"default"):raise nt.RPCError("Effective isolation not verified")
    servers=rpc.request("mcpServerStatus/list",{"threadId":tid,"limit":100})
    config=rpc.request("config/read",{"includeLayers":False,"cwd":str(cwd)}).get("config")
    nt.verify_isolation(servers,config)
    return tid
