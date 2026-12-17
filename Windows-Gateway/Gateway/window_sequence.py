"""Bounded multi-window batch orchestration; no input or OS permissions here."""
import json, math, re
KINDS=frozenset(("observe","capture","invoke","set_text","focus","type","insert_text","key","click","move","drag","scroll"))
MAX_BATCHES=3
MAX_STEPS=12
MAX_BYTES=32768

def validate(batches):
    if not isinstance(batches,list) or not 2<=len(batches)<=MAX_BATCHES:
        raise ValueError("Select 2-3 explicit window batches")
    total=0
    for batch in batches:
        if not isinstance(batch,dict) or set(batch)!={"exe","title","hwnd","pid","created","steps"}:
            raise ValueError("Use exact desktop_find identity and steps")
        exe,title=batch["exe"],batch["title"]
        if not isinstance(exe,str) or not re.fullmatch(r"[\w .()-]{1,100}\.exe",exe,re.I) or not isinstance(title,str) or not 1<=len(title)<=200:
            raise ValueError("Invalid target identity")
        if any(type(batch[k]) is not int or not 0<batch[k]<2**64 for k in ("hwnd","pid")):
            raise ValueError("Invalid window or process ID")
        created=batch["created"]
        if type(created) not in (int,float) or not math.isfinite(created) or created<=0:
            raise ValueError("Invalid process creation time")
        steps=batch["steps"]
        if not isinstance(steps,list) or not steps or any(not isinstance(s,dict) or s.get("action") not in KINDS for s in steps):
            raise ValueError("Invalid actions")
        total+=len(steps)
    if total>MAX_STEPS:raise ValueError("At most 12 total actions")
    raw=json.dumps(batches,ensure_ascii=True,allow_nan=False)
    if len(raw)>MAX_BYTES:raise ValueError("Window sequence too large")
    # Defensive copy prevents caller mutation between batches.
    return json.loads(raw)

def execute(batches,dispatch,cancelled=lambda:False):
    plan=validate(batches)
    completed=[]
    for index,b in enumerate(plan):
        if cancelled():
            return {"ok":False,"completed":completed,"failed_batch":index,"failure":{"error":"cancelled"},"inspect_before_retry":True}
        payload={"operation":"execute","exe":b["exe"],"title":b["title"],"hwnd":b["hwnd"],"expected_pid":b["pid"],"expected_created":b["created"],"steps":b["steps"]}
        try:
            receipt=dispatch(payload)
            if not isinstance(receipt,dict):raise RuntimeError("Invalid receipt")
            if receipt.get("ok") is False or receipt.get("passed") is False or "error" in receipt:
                return {"ok":False,"completed":completed,"failed_batch":index,"failure":receipt,"inspect_before_retry":True}
            target=receipt.get("target",{})
            results=receipt.get("results")
            if (target.get("hwnd"),target.get("pid"),target.get("created"),str(target.get("exe","")).casefold(),target.get("title"))!=(b["hwnd"],b["pid"],b["created"],b["exe"].casefold(),b["title"]) or not isinstance(results,list) or len(results)!=len(b["steps"]):
                raise RuntimeError("Unverified batch receipt")
            if any(not isinstance(r,dict) or r.get("action")!=s["action"] or r.get("ok") is False for r,s in zip(results,b["steps"])):
                raise RuntimeError("Unverified action receipt")
            completed.append(receipt)
        except Exception as exc:
            return {"ok":False,"completed":completed,"failed_batch":index,"failure":{"error":type(exc).__name__},"inspect_before_retry":True}
    return {"ok":True,"completed":completed,"batches":len(completed)}
