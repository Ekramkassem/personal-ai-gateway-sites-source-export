"""Native Codex advisory console candidate. No live dispatch until an exact proof is approved."""
import json,hashlib,os,re,sqlite3,time,uuid,threading
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime,timezone
import codex_usage as local
ROOT=local.ROOT
FORK="01a26f2f-2fd1-7c00-bbc5-d5867448efea"
ORIGINAL="01a268b4-39a2-78b2-aa3d-faabb627ad05"
FALLBACK_MODELS={"gpt-6.3-astra":("medium",),"gpt-6.2-sol":("medium",),"gpt-6.1-terra":("low",),"gpt-6-luna":("low",)}
MODELS=dict(FALLBACK_MODELS)
CATALOG_PATH=ROOT/"Logs/gateway-model-catalog-20261213.json"
CATALOG_DEFAULTS={}
CATALOG_UTC=None
def model_catalog():
    global CATALOG_UTC
    try:
        if not local.regular(CATALOG_PATH) or CATALOG_PATH.stat().st_size>65536:raise ValueError("Catalog unavailable")
        d=json.loads(CATALOG_PATH.read_text(encoding="utf-8-sig"))
        if d.get("ok") is not True or not isinstance(d.get("models"),dict) or not 1<=len(d["models"])<=100:raise ValueError("Invalid catalog")
        models={}
        for name,eff in d["models"].items():
            if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}",name) or not isinstance(eff,list) or not 1<=len(eff)<=20 or any(not isinstance(e,str) or not re.fullmatch(r"[a-z0-9_-]{1,32}",e) for e in eff):raise ValueError("Invalid model catalog")
            models[name]=tuple(dict.fromkeys(eff))
        defaults={m:d.get("defaults",{}).get(m) for m in models}
        MODELS.clear();MODELS.update(models)
        CATALOG_DEFAULTS.clear();CATALOG_DEFAULTS.update({m:v if v in models[m] else models[m][0] for m,v in defaults.items()})
        CATALOG_UTC=d.get("finished_utc")
    except (OSError,ValueError,TypeError,AttributeError):pass
    return dict(MODELS)
def mode_of(d):return d["mode"] if "mode" in d.keys() else "advisory"
model_catalog()
TERMINAL={"completed","failed","interrupted","cancelled","blocked"}
ACTIVE={"queued","admitted","sending","running","stopping","uncertain"}
FULL_PREFIX="Explicit full-access coding session under the signed-in Windows user. Perform only the requested engineering task; preserve unrelated files and active projects. No administrator elevation. Use tools and tests when needed.\n\n"
PREFIX="Engineering advisory only. Use the existing BRAIN context. Do not modify files, run commands, call tools or subagents, use the network, request permissions, trade, or access credentials. Answer the question in text only.\n\n"
def utc():return datetime.now(timezone.utc).isoformat()
def valid_id(x):return isinstance(x,str) and bool(re.fullmatch(r"[0-9a-f]{32}",x))
def uuid_id(x):
    try:return isinstance(x,str) and str(uuid.UUID(x))==x
    except (ValueError,TypeError,AttributeError):return False
def command(d):
    if not isinstance(d,dict) or set(d) not in ({"id","thread","model","effort","message"},{"id","thread","model","effort","message","mode"}):raise ValueError("Exact message fields required")
    if not valid_id(d["id"]):raise ValueError("Invalid request ID")
    if not isinstance(d["thread"],str) or not (d["thread"]=="new" or uuid_id(d["thread"])) or d["thread"]==ORIGINAL:raise ValueError("Unknown or protected thread")
    if mode_of(d) not in ("advisory","full_coding"):raise ValueError("Unknown session mode")
    if mode_of(d)=="full_coding" and d["thread"] in (FORK,ORIGINAL):raise ValueError("Protected advisory thread")
    m=d["model"];e=d["effort"]
    choices=model_catalog()
    if not isinstance(m,str) or m not in choices or e not in choices[m]:raise ValueError("Unverified model/effort choice")
    s=d["message"]
    if not isinstance(s,str) or not s.strip() or len(s)>12000 or len(s.encode("utf-8"))>48000 or "\x00" in s:raise ValueError("Message must be 1–12000 characters")
    return d
def request_text(d):
    if not valid_id(d["id"]):raise ValueError("Invalid request ID")
    return (FULL_PREFIX if mode_of(d)=="full_coding" else PREFIX)+"Gateway request identity: "+d["id"]+"\n\n"+d["message"]
def input_digest(d):return hashlib.sha256(request_text(d).encode("utf-8")).hexdigest()
def digest(d):
    v=dict(d)
    if mode_of(v)=="advisory":v.pop("mode",None)
    return hashlib.sha256(json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
class Journal:
    def __init__(self,p):
        self.path=Path(p)
        self.path.parent.mkdir(exist_ok=True)
        if not local.regular(self.path.parent):raise RuntimeError("Journal folder identity changed")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY,created TEXT NOT NULL,label TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,digest TEXT NOT NULL,thread TEXT NOT NULL,model TEXT NOT NULL,effort TEXT NOT NULL,message TEXT NOT NULL,state TEXT NOT NULL,turn TEXT,answer TEXT NOT NULL DEFAULT '',error TEXT,updated TEXT NOT NULL)")
            if "sent_input_sha" not in {x[1] for x in c.execute("PRAGMA table_info(requests)")}:
                c.execute("ALTER TABLE requests ADD COLUMN sent_input_sha TEXT")
            if "mode" not in {x[1] for x in c.execute("PRAGMA table_info(threads)")}:c.execute("ALTER TABLE threads ADD COLUMN mode TEXT NOT NULL DEFAULT 'advisory'")
            if "mode" not in {x[1] for x in c.execute("PRAGMA table_info(requests)")}:c.execute("ALTER TABLE requests ADD COLUMN mode TEXT NOT NULL DEFAULT 'advisory'")
            c.execute("INSERT OR IGNORE INTO threads(id,created,label) VALUES(?,?,?)",(FORK,utc(),"BRAIN · Astra supervisor (migrated)"))
        self.root=self.path.parent.parent.parent
        self.refresh_supervisor()
    def refresh_supervisor(self):
        import supervisor_sync as sync
        p=sync.pointer(self.root)
        self.supervisor=p["thread_id"]
        with self.connect() as c:
            c.execute("INSERT OR IGNORE INTO threads(id,created,label) VALUES(?,?,?)",(self.supervisor,utc(),"BRAIN · Astra supervisor (current)"))
        return self.supervisor
    @contextmanager
    def connect(self):
        c=sqlite3.connect(self.path,timeout=3);c.row_factory=sqlite3.Row
        try:
            with c:yield c
        finally:c.close()
    def list_threads(self):
        with self.connect() as c:return [dict(r) for r in c.execute("SELECT id,created,label,mode FROM threads ORDER BY created DESC LIMIT 100")]
    def active(self):
        with self.connect() as c:
            row=c.execute("SELECT id,thread,model,effort,mode,state,turn,error,updated,(sent_input_sha IS NOT NULL) AS recoverable FROM requests WHERE state IN ('queued','admitted','sending','running','stopping','uncertain') ORDER BY rowid DESC LIMIT 1").fetchone()
            return dict(row) if row else None
    def latest(self,thread=None):
        with self.connect() as c:
            sql="SELECT id,thread,model,effort,mode,state,turn,answer,error,updated,message,(sent_input_sha IS NOT NULL) AS recoverable FROM requests"
            rows=c.execute(sql+(" WHERE thread=?" if thread else "")+" ORDER BY rowid DESC LIMIT 60",(thread,) if thread else ()).fetchall()
            return [dict(r) for r in rows]
    def get(self,i):
        with self.connect() as c:
            r=c.execute("SELECT * FROM requests WHERE id=?",(i,)).fetchone()
            return dict(r) if r else None
    def submit(self,d):
        d=command(d);i=d["id"];h=digest(d)
        self.refresh_supervisor()
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT digest,state FROM requests WHERE id=?",(i,)).fetchone()
            if old:
                if old["digest"]!=h:raise ValueError("Request ID already bound to different input")
                return {"id":i,"state":old["state"],"duplicate":True}
            if d["thread"]!=self.supervisor and d["thread"]==FORK:raise ValueError("Retired supervisor; select current conversation")
            if d["thread"]!="new":
                thread=c.execute("SELECT mode FROM threads WHERE id=?",(d["thread"],)).fetchone()
                if not thread or thread["mode"]!=mode_of(d):raise ValueError("Unknown thread or session mode mismatch")
            if mode_of(d)=="full_coding" and d["thread"]==self.supervisor:raise ValueError("Protected supervisor thread")
            if c.execute("SELECT 1 FROM requests WHERE state IN ('queued','admitted','sending','running','stopping','uncertain') LIMIT 1").fetchone():raise RuntimeError("Another request is active or needs reconciliation")
            c.execute("INSERT INTO requests(id,digest,thread,model,effort,message,state,updated,mode) VALUES(?,?,?,?,?,?,?,?,?)",(i,h,d["thread"],d["model"],d["effort"],d["message"],"queued",utc(),mode_of(d)))
            return {"id":i,"state":"queued","duplicate":False}
    def transition(self,i,prior,state,**fields):
        if not valid_id(i) or not set(prior)<=ACTIVE|TERMINAL or state not in ACTIVE|TERMINAL or set(fields)-{"thread","turn","answer","error","sent_input_sha"}:raise ValueError("Invalid transition")
        allowed={"queued":{"admitted","cancelled","blocked","failed"},"admitted":{"sending","blocked","failed","cancelled"},"sending":{"running","uncertain","failed"},"running":{"running","stopping","completed","failed","interrupted","uncertain"},"stopping":{"stopping","completed","failed","interrupted","uncertain"}}
        if any(state not in allowed.get(x,set()) for x in prior):raise ValueError("Illegal state edge")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT * FROM requests WHERE id=?",(i,)).fetchone()
            if not row or row["state"] not in prior:return False
            if "thread" in fields:
                t=fields["thread"]
                if not uuid_id(t) or t==ORIGINAL or (row["thread"]!="new" and row["thread"]!=t):raise ValueError("Invalid thread binding")
                if row["thread"]=="new":
                    c.execute("INSERT INTO threads(id,created,label,mode) VALUES(?,?,?,?)",(t,utc(),("Full coding · " if row["mode"]=="full_coding" else "BRAIN · native ")+t[:8],row["mode"]))
            if "sent_input_sha" in fields:
                if state!="sending" or row["sent_input_sha"] is not None or fields["sent_input_sha"]!=input_digest(row):raise ValueError("Invalid sent input binding")
            if "turn" in fields and (not uuid_id(fields["turn"]) or row["turn"] not in (None,fields["turn"])):raise ValueError("Turn identity mismatch")
            if "answer" in fields and (not isinstance(fields["answer"],str) or len(fields["answer"])>100000):raise ValueError("Answer cap")
            args={"state":state,"updated":utc(),**fields}
            c.execute("UPDATE requests SET "+",".join(k+"=?" for k in args)+" WHERE id=?",(*args.values(),i))
            return True
    def cancel_queued(self,i):return self.transition(i,{"queued"},"cancelled")
    def reconcile_verified(self,i,thread,turn,status,answer,input_sha=None):
        """Internal evidence-only edge; exact provider terminal evidence required."""
        if not valid_id(i) or not uuid_id(thread) or thread==ORIGINAL or not uuid_id(turn) or status not in ("completed","failed","interrupted") or not isinstance(answer,str) or len(answer)>100000:raise ValueError("Invalid reconciliation evidence")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT * FROM requests WHERE id=? AND thread=? AND state='uncertain'",(i,thread)).fetchone()
            if not row or row["turn"] not in (None,turn):return False
            if row["sent_input_sha"] is not None:
                if input_sha!=row["sent_input_sha"] or input_sha!=input_digest(row):return False
            elif row["turn"] is None:return False
            partial=row["answer"] or "";error=None
            if partial and (not answer or (partial.startswith(answer) and len(answer)<len(partial))):
                if status=="completed":return False
                answer=partial;error="Partial streamed response; provider did not persist the full text"
            return c.execute("UPDATE requests SET state=?,turn=?,answer=?,error=?,updated=? WHERE id=? AND thread=? AND state='uncertain'",(status,turn,answer,error,utc(),i,thread)).rowcount==1
    def recover(self):
        # Never replay a command after an unclean exit.
        with self.connect() as c:
            c.execute("UPDATE requests SET state='blocked',error='Console restarted before admission; submit a new request explicitly',updated=? WHERE state='queued'",(utc(),))
            c.execute("UPDATE requests SET state='blocked',error='Console restarted before durable send; submit a new request explicitly',updated=? WHERE state='admitted'",(utc(),))
            c.execute("UPDATE requests SET state='uncertain',error='Prior send may have reached Codex; reconcile before any new turn',updated=? WHERE state IN ('sending','running','stopping')",(utc(),))
def live_gate(root=ROOT):
    # A separate real integration proof must exist before exposing live sends.
    p=root/"Logs/native-console-live-approved.json"
    if not p.is_file():return False
    try:
        if not local.regular(p) or p.stat().st_size>4096:return False
        d=json.loads(p.read_text(encoding="utf-8-sig"))
        files=("native_console.py","native_turn.py","native_console_web.py","supervisor_sync.py")
        hashes={f:hashlib.sha256((Path(__file__).parent/f).read_bytes()).hexdigest() for f in files}
        return d.get("verified") is True and d.get("source_hashes")==hashes and d.get("scope")=="read-only-advisory" and d.get("actual_native_turn_verified") is True and d.get("actual_interrupt_verified") is True
    except (OSError,ValueError,TypeError):return False

def coding_gate(root=ROOT):
    if not live_gate(root):return False
    try:
        d=json.loads((root/"Logs/native-console-live-approved.json").read_text(encoding="utf-8-sig"))
        return d.get("full_coding_verified") is True and d.get("full_coding_scope")=="windows-user-explicit"
    except (OSError,ValueError,TypeError):return False
