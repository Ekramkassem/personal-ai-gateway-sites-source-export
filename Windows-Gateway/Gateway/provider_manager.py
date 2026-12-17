"""Provider manager for human-initiated local coding exchanges.

The shared folder is not an OS sandbox. A separate local ledger pins requests
and captured responses. No provider calls, subprocesses or project writes.
"""
import argparse, json, sqlite3, uuid
from contextlib import contextmanager
from pathlib import Path
import provider_exchange as e

ROOT=e.ROOT
SCHEMA="provider-manager-v1"
FINAL={"accepted","needs_revision","cancelled"}
MODES={"advisory","code_review","implementation","debugging","architecture","testing","second_opinion"}
class Manager:
    def __init__(self,root=ROOT):
        self.root=Path(root).absolute()
        self.exchange=e.Exchange(self.root/"RemoteExchange"/"ProviderExchange")
        self.private=e.safe_path(self.root,["Memory","ProviderExchange"])
        self.private.mkdir(parents=True,exist_ok=True)
        self.db=e.safe_path(self.private,["ledger.sqlite3"])
        with self.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY,provider TEXT NOT NULL,session TEXT NOT NULL,
                parent TEXT,project TEXT NOT NULL,mode TEXT NOT NULL,
                request_hash TEXT NOT NULL,phase TEXT NOT NULL,
                result_hash TEXT,review TEXT,created TEXT NOT NULL,updated TEXT NOT NULL,
                FOREIGN KEY(parent) REFERENCES tasks(id))""")
    @contextmanager
    def tx(self):
        e.check_plain(self.db)
        c=sqlite3.connect(self.db,timeout=5,isolation_level=None)
        c.row_factory=sqlite3.Row
        try:
            c.execute("PRAGMA foreign_keys=ON");c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:c.execute("ROLLBACK")
            raise
        finally:c.close()
    def _row(self,c,id):
        row=c.execute("SELECT * FROM tasks WHERE id=?",(e.check_id(id),)).fetchone()
        if not row:raise ValueError("Unknown task")
        return dict(row)
    def _request(self,row):
        req=self.exchange.request(row["provider"],row["id"],expected_hash=row["request_hash"])
        if req["request_sha256"]!=row["request_hash"]:raise ValueError("Request differs from local ledger")
        return req
    def prepare(self,project,instructions,context="",files=None,*,provider="gemini",mode="implementation",task_id=None,parent=None):
        e.check_provider(provider)
        if mode not in MODES:raise ValueError("Unsupported mode")
        task_id=e.check_id(task_id or uuid.uuid4().hex)
        if parent==task_id:raise ValueError("Self parent")
        files=files or {}
        if not isinstance(files,dict) or len(files)>e.MAX_ARTIFACTS:raise ValueError("Invalid inputs")
        manifest=[];seen=set();size=0
        for name,b in sorted(files.items()):
            e.safe_rel(name)
            if name.casefold() in seen or not isinstance(b,bytes):raise ValueError("Invalid input")
            seen.add(name.casefold());size+=len(b)
            if size>e.MAX_ARTIFACT:raise ValueError("Input package too large")
            manifest.append({"path":name,"size":len(b),"sha256":e.digest(b)})
        with self.tx() as c:
            prior=c.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
            session=prior["session"] if prior else uuid.uuid4().hex
            if parent:
                p=self._row(c,parent)
                if p["provider"]!=provider or p["project"]!=project or p["phase"] not in ("accepted","needs_revision"):
                    raise ValueError("Parent task not reviewed or incompatible")
                session=p["session"]
                context=("Session "+session+"; follow-up to task "+parent+"; reviewed response "+str(p["result_hash"])+".\n"+context)
            context="Mode: "+mode+"\nSession: "+session+"\n"+context
            req={"schema":"gateway-manual-provider-v1","provider":provider,"task_id":task_id,
                 "project":e.bounded_text(project,200),"instructions":e.bounded_text(instructions,60000),
                 "context":e.bounded_text(context,60000),"inputs":manifest,"mode":"human_initiated","automatic_execution":False}
            h=e.digest(e.canonical(req))
            if prior:
                if prior["request_hash"]!=h or prior["parent"]!=parent or prior["mode"]!=mode:raise ValueError("Conflicting task retry")
                self._request(dict(prior))
                return self._row(c,task_id)
            # Never overwrite a request found in an orphaned shared folder.
            folder=self.exchange.folder(provider,task_id)
            if (folder/"request.json").exists():
                existing=self.exchange.request(provider,task_id)
                if existing["request_sha256"]!=h:raise ValueError("Unregistered request exists; reconciliation required")
            result=self.exchange.create(provider,task_id,project,instructions,context,files)
            if result["request_sha256"]!=h:raise ValueError("Package identity mismatch")
            now=e.utc()
            c.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (task_id,provider,session,parent,project,mode,h,"awaiting_manual_start",None,None,now,now))
            return self._row(c,task_id)
    def started(self,id):
        with self.tx() as c:
            row=self._row(c,id);self._request(row)
            if row["phase"]=="awaiting_manual_start":
                c.execute("UPDATE tasks SET phase='manual_started',updated=? WHERE id=?",(e.utc(),id))
            elif row["phase"]!="manual_started":raise ValueError("Task not awaiting start")
            return self._row(c,id)
    def prompt(self,id):
        with self.tx() as c:
            row=self._row(c,id);self._request(row)
            return self.exchange.prompt(row["provider"],id)
    def status(self,id):
        with self.tx() as c:
            row=self._row(c,id);self._request(row)
            response=self.exchange.inspect(row["provider"],id)
            return {**row,"exchange_state":response["state"],"exchange_error":response.get("error"),
                    "folder":response["folder"],"manual_only":True}
    def _capture(self,row):
        self._request(row)
        result=self.exchange.inspect(row["provider"],row["id"])
        if result["state"]!="ready_for_review":raise ValueError("No valid response: "+result["state"])
        response=result["response"];h=result["response_sha256"]
        dest=e.safe_path(self.private,["reviews",row["id"],h])
        folder=self.exchange.folder(row["provider"],row["id"])
        for a in response["artifacts"]:
            parts=e.safe_rel(a["path"])
            b=e.read_bytes(e.safe_path(folder,["output",*parts]),e.MAX_ARTIFACT)
            if len(b)!=a["size"] or e.digest(b)!=a["sha256"]:raise ValueError("Output changed during collection")
            p=e.safe_path(dest,["artifacts",*parts])
            try:e.atomic(p,b)
            except FileExistsError:
                if e.read_bytes(p,e.MAX_ARTIFACT)!=b:raise ValueError("Review archive conflict")
        p=e.safe_path(dest,["response.json"])
        try:e.write_json(p,response)
        except FileExistsError:
            if e.read_json(p)!=response:raise ValueError("Review receipt conflict")
        return h
    def collect(self,id):
        with self.tx() as c:
            row=self._row(c,id)
            if row["phase"]=="ready_for_review":
                self._receipt(row);return row
            if row["phase"]!="manual_started":raise ValueError("Mark manual start first")
            h=self._capture(row)
            c.execute("UPDATE tasks SET phase='ready_for_review',result_hash=?,updated=? WHERE id=?",(h,e.utc(),id))
            return self._row(c,id)
    def _receipt(self,row):
        h=row["result_hash"]
        if not h or not e.SHA.fullmatch(h):raise ValueError("No collected receipt")
        p=e.safe_path(self.private,["reviews",row["id"],h])
        data=e.read_json(e.safe_path(p,["response.json"]))
        if e.digest(e.canonical(data))!=h or data["request_sha256"]!=row["request_hash"] or data["task_id"]!=row["id"]:
            raise ValueError("Review identity mismatch")
        for a in data["artifacts"]:
            b=e.read_bytes(e.safe_path(p,["artifacts",*e.safe_rel(a["path"])]),e.MAX_ARTIFACT)
            if len(b)!=a["size"] or e.digest(b)!=a["sha256"]:raise ValueError("Review artifact changed")
        return {"response":data,"review_folder":str(p),"response_sha256":h}
    def receipt(self,id):
        with self.tx() as c:return self._receipt(self._row(c,id))
    def review(self,id,decision,notes):
        if decision not in ("accepted","needs_revision"):raise ValueError("Invalid review decision")
        notes=e.bounded_text(notes,20000)
        with self.tx() as c:
            row=self._row(c,id);self._receipt(row)
            if row["phase"]==decision and row["review"]==notes:return row
            if row["phase"]!="ready_for_review":raise ValueError("Task not pending review")
            c.execute("UPDATE tasks SET phase=?,review=?,updated=? WHERE id=?",(decision,notes,e.utc(),id))
            return self._row(c,id)
    def cancel(self,id):
        with self.tx() as c:
            row=self._row(c,id)
            if row["phase"]=="cancelled":return row
            if row["phase"] not in ("awaiting_manual_start","manual_started"):raise ValueError("Cannot cancel reviewed task")
            c.execute("UPDATE tasks SET phase='cancelled',updated=? WHERE id=?",(e.utc(),id))
            return self._row(c,id)
    def list(self):
        with self.tx() as c:return [dict(r) for r in c.execute("SELECT * FROM tasks ORDER BY updated DESC,id DESC LIMIT 100")]
def snapshot(manager):
    import html
    from provider_exchange import render
    # The manager's ledger is the source of task status, not the shared folder.
    x=html.escape
    rows=[]
    for row in manager.list():
        try:
            s=manager.status(row["id"])
            prompt=manager.prompt(row["id"])
            response=manager.receipt(row["id"]) if row["result_hash"] else {}
        except (OSError,ValueError,KeyError,TypeError) as err:
            s={"exchange_state":"invalid: "+str(err)};prompt="";response={}
        rows.append("<article><h2>"+x(row["project"])+"</h2><p>"+x(row["phase"])+" / "+x(s["exchange_state"])+"</p><p>"+x(row["id"])+"</p><details><summary>Prompt</summary><pre>"+x(prompt)+"</pre></details><details><summary>Collected result</summary><pre>"+x(json.dumps(response,ensure_ascii=False,indent=2))+"</pre></details></article>")
    return "<!doctype html><html><meta charset='utf-8'><title>Gateway · Providers</title><style>body{font:15px Segoe UI, sans-serif;background:#1b1924;color:#ebe8f2;max-width:1000px;margin:35px auto;padding:0 20px}article{background:#262331;padding:20px;border:1px solid #494154;border-radius:12px;margin:12px 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}a{color:#c9b4ff}summary{cursor:pointer}</style><main><a href='../GatewayDashboard/index.html'>← Gateway</a><h1>AI Providers · Gemini</h1><p>Manual file exchange · Antigravity reserved · No automatic model invocation</p>"+("".join(rows) or "<p>No tasks.</p>")+"</main></html>"
def publish(m):
    path=e.safe_path(m.root,["Logs","GeminiCollaboration","index.html"])
    e.atomic(path,snapshot(m).encode("utf-8"),replace=True)
    return str(path)
def main():
    ap=argparse.ArgumentParser();sub=ap.add_subparsers(dest="op",required=True)
    p=sub.add_parser("prepare");p.add_argument("--project",required=True);p.add_argument("--instructions",required=True);p.add_argument("--context",default="");p.add_argument("--id");p.add_argument("--parent");p.add_argument("--mode",default="implementation",choices=sorted(MODES))
    # Explicit file selections only; there is no directory crawl.
    p.add_argument("--input",action="append",default=[],metavar="RELATIVE_NAME=ABSOLUTE_FILE")
    for op in ("started","status","prompt","collect","receipt","cancel"):
        p=sub.add_parser(op);p.add_argument("id")
    p=sub.add_parser("review");p.add_argument("id");p.add_argument("decision",choices=["accepted","needs_revision"]);p.add_argument("notes")
    sub.add_parser("list");sub.add_parser("refresh")
    a=ap.parse_args();m=Manager()
    if a.op=="prepare":
        files={}
        for item in a.input:
            name,sep,path=item.partition("=")
            if not sep or name in files:raise ValueError("Invalid input mapping")
            src=Path(path)
            if not src.is_absolute():raise ValueError("Explicit absolute input path required")
            files[name]=e.read_bytes(e.safe_path(src.parent,[src.name]),e.MAX_ARTIFACT)
        v=m.prepare(a.project,a.instructions,a.context,files,task_id=a.id,parent=a.parent,mode=a.mode)
    elif a.op=="review":v=m.review(a.id,a.decision,a.notes)
    elif a.op=="refresh":v={"dashboard":publish(m)}
    elif a.op=="list":v=m.list()
    else:v=getattr(m,a.op)(a.id)
    if a.op=="prompt":print(v)
    else:publish(m);print(json.dumps(v,ensure_ascii=True,indent=2))
if __name__=="__main__":main()
