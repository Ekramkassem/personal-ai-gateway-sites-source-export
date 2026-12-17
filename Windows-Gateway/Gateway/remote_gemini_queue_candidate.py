"""Private Gateway Gemini queue operations. No hosted credential access or model invocation."""
import provider_exchange as e
import code_collaboration as c
from provider_manager import Manager,MODES
import gemini_queue_local as q
FIELDS={
 "gemini_queue_prepare":("task_id","project","instructions","context","inputs"),
 "gemini_queue_enqueue":("task_id","request_sha256","approval"),
 "gemini_queue_status":("task_id",),
 "gemini_queue_receipt":("task_id",),
 "gemini_queue_artifact":("task_id","path","offset"),
 "gemini_queue_prompt":(),
}
MUTATIONS={"gemini_queue_prepare","gemini_queue_enqueue"}
def validate(op,a):
 if op not in FIELDS or not isinstance(a,dict) or set(a)!=set(FIELDS[op]):raise ValueError("Queue schema")
 if "task_id" in a:e.check_id(a["task_id"])
 if op=="gemini_queue_prepare":
  e.bounded_text(a["project"],200);e.bounded_text(a["instructions"],12000)
  if not isinstance(a["context"],str) or len(a["context"].encode("utf-8"))>12000 or "\0" in a["context"]:raise ValueError("Context")
  inputs=a["inputs"]
  if not isinstance(inputs,dict) or len(inputs)>32:raise ValueError("Input manifest")
  if len({k.casefold() for k in inputs})!=len(inputs):raise ValueError("Duplicate input")
  for name,h in inputs.items():
   c.rel(name);e.safe_rel(name);c.digest(h)
 if op=="gemini_queue_enqueue":
  c.digest(a["request_sha256"])
  if a["approval"]!="approve_selected_upload":raise ValueError("Explicit upload approval required")
 if op=="gemini_queue_artifact":
  c.rel(a["path"]);e.safe_rel(a["path"])
  if type(a["offset"]) is not int or not 0<=a["offset"]<=q.MAX_FILE:raise ValueError("Offset")
def execute(op,a,store,manager=None):
 validate(op,a)
 if op=="gemini_queue_prompt":return {"prompt":q.PROMPT,"manual_start_required":True}
 m=manager or Manager()
 t=a["task_id"]
 if op=="gemini_queue_prepare":
  files={};total=0
  for name,h in a["inputs"].items():
   raw=e.read_bytes(store.blob(h),q.MAX_FILE)
   if e.digest(raw)!=h:raise ValueError("Sealed artifact digest mismatch")
   raw.decode("utf-8")
   if b"\0" in raw:raise ValueError("NUL in text input")
   total+=len(raw)
   if total>e.MAX_ARTIFACT:raise ValueError("Input package too large")
   files[name]=raw
  m.prepare(a["project"],a["instructions"],a["context"],files,task_id=t)
  info=q.preflight(m,t)
  return {**info,"state":"prepared_locally","upload_authorized":False}
 if op=="gemini_queue_enqueue":
  if m.status(t)["request_hash"]!=a["request_sha256"]:raise ValueError("Request changed")
  return q.enqueue(m,t,True)
 if op=="gemini_queue_status":return q.status(m,t)
 if op=="gemini_queue_receipt":
  r=m.receipt(t);return {"response_sha256":r["response_sha256"],"response":r["response"]}
 if op=="gemini_queue_artifact":return q.artifact(m,t,a["path"],a["offset"])
 raise ValueError("Unsupported")
