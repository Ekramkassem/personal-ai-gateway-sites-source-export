"""Local, credential-free facade for the deployed Gemini V3 queue.

Uses the installed publication helper; never reads DPAPI state or invokes a model.
A queue intent is an explicit authorization to transmit the selected package.
Local state is not proof of a live Gemini session or hosted assignment.
"""
import importlib.util
import difflib
from pathlib import Path
import provider_exchange as e
from provider_manager import Manager

BRIDGE_DIR=Path(r"C:\Users\YOSIF\Documents\Codex\2026-12-14\create-a-new-site-with-sites\gemini-connector")
MAX_FILE=131072
MAX_PACKAGE=1000000
PROMPT=("Use the connected Gemini Task Queue. Call get_next_task. If assigned, read the task, "
        "context and input files. Complete the requested proposal, stage output files, verify their "
        "hashes and call submit_result. Do not execute or apply proposed code. If empty or "
        "awaiting_collection, report the actual state.")

def load_helper():
    path=BRIDGE_DIR/"provider_queue.py"
    spec=importlib.util.spec_from_file_location("deployed_gemini_queue_helper",path)
    if spec is None or spec.loader is None:raise RuntimeError("Deployed queue helper unavailable")
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

def preflight(m,task_id):
    row=m.status(task_id)
    req=m.exchange.request("gemini",task_id,expected_hash=row["request_hash"])
    folder=m.exchange.folder("gemini",task_id)
    if len(req["inputs"])>32:raise ValueError("Hosted input count exceeds 32")
    inputs={}
    for a in req["inputs"]:
        raw=e.read_bytes(e.safe_path(folder,["input",*e.safe_rel(a["path"])]),MAX_FILE)
        if len(raw)!=a["size"] or e.digest(raw)!=a["sha256"]:raise ValueError("Input identity mismatch")
        inputs[a["path"]]=raw.decode("utf-8")
        if "\x00" in inputs[a["path"]]:raise ValueError("NUL in text input")
    # Same serialization and fixed-length placeholder as deployed bridge.
    size=len(e.canonical({"action":"publish","task_id":task_id,"capability_hash":"0"*64,"request":req,"inputs":inputs}))
    if size>MAX_PACKAGE:raise ValueError("Hosted package exceeds 1 MB")
    return {"task_id":task_id,"request_sha256":row["request_hash"],"input_count":len(inputs),"package_bytes":size}

def enqueue(m,task_id,approve_upload=False,helper=None):
    if approve_upload is not True:raise ValueError("Explicit approval to upload selected files required")
    manifest=preflight(m,task_id)
    result=(helper or load_helper()).enqueue(m,task_id)
    if result["request_sha256"]!=manifest["request_sha256"]:raise ValueError("Queue intent hash mismatch")
    return {**manifest,"state":"queued_locally","gemini_launch_required":True}

def status(m,task_id):
    row=m.status(task_id)
    p=e.safe_path(m.root,["Memory","ProviderExchange","queue-intents",e.check_id(task_id)+".json"])
    intent=False
    if p.exists():
        data=e.read_json(p)
        intent=data=={"schema":"gemini-queue-intent-v1","task_id":task_id,"request_sha256":row["request_hash"]}
        if not intent:raise ValueError("Queue intent identity mismatch")
    return {"task_id":task_id,"project":row["project"],"phase":row["phase"],
            "exchange_state":row["exchange_state"],"request_sha256":row["request_hash"],
            "queue_intent":intent,"result_sha256":row["result_hash"],
            "status_scope":"local ledger; not hosted assignment or model activity"}

def artifact(m,task_id,path,offset=0):
    r=m.receipt(task_id);match=next((a for a in r["response"]["artifacts"] if a["path"]==path),None)
    if match is None:raise ValueError("Not in reviewed artifact manifest")
    raw=e.read_bytes(e.safe_path(Path(r["review_folder"]),["artifacts",*e.safe_rel(path)]),MAX_FILE)
    if len(raw)!=match["size"] or e.digest(raw)!=match["sha256"]:raise ValueError("Archive changed")
    if type(offset) is not int or not 0<=offset<=len(raw):raise ValueError("Invalid offset")
    raw[:offset].decode("utf-8")
    end=min(len(raw),offset+12000)
    while end<len(raw) and raw[end]&0xc0==0x80:end-=1
    return {"path":path,"text":raw[offset:end].decode("utf-8"),"sha256":match["sha256"],"size":len(raw),"next_offset":end,"eof":end==len(raw)}

def diff(m,task_id):
    row=m.status(task_id);r=m.receipt(task_id)
    req=m.exchange.request("gemini",task_id,expected_hash=row["request_hash"])
    inputs={a["path"]:a for a in req["inputs"]};folder=m.exchange.folder("gemini",task_id)
    result=[]
    for a in r["response"]["artifacts"]:
        name=a["path"];before=b""
        if name in inputs:
            before=e.read_bytes(e.safe_path(folder,["input",*e.safe_rel(name)]),MAX_FILE)
            if e.digest(before)!=inputs[name]["sha256"]:raise ValueError("Input changed")
        after=e.read_bytes(e.safe_path(Path(r["review_folder"]),["artifacts",*e.safe_rel(name)]),MAX_FILE)
        if e.digest(after)!=a["sha256"] or len(after)!=a["size"]:raise ValueError("Archive changed")
        result.extend(difflib.unified_diff(before.decode("utf-8").splitlines(keepends=True),after.decode("utf-8").splitlines(keepends=True),fromfile="input/"+name if name in inputs else "/dev/null",tofile="proposal/"+name))
    return "".join(result) or "No textual differences."
