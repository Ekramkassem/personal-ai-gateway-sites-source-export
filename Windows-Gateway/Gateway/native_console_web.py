"""On-demand private loopback UI. No remote listener or arbitrary commands."""
import html,json,secrets,threading,time,sys
from http.server import BaseHTTPRequestHandler,HTTPServer
from pathlib import Path
from urllib.parse import urlsplit,parse_qs
import native_console as n
import native_turn
import codex_usage as local
ROOT=n.ROOT
PORT=4201
HOST="127.0.0.1"
MAX_BODY=65536
import ui_theme as ui
HTML="""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Gateway | Native Console</title><link rel="stylesheet" href="/style.css"><main class="console-layout"><aside><div class="brand"><span class="brand-mark">G</span>Native console</div><button id="new" class="new-thread">＋ New conversation</button><div class="group">Owned threads</div><div id="threads"></div><div class="side-info"><span class="dot"></span> Local Codex connection<p>Original T3 history is protected.</p></div></aside><section class="workspace"><header><div><div class="eyebrow">Workspace / Native</div><h1>Engineering console</h1></div><button id="refresh" class="action">Refresh</button></header><div class="gate-strip" id="gate">Connecting…</div><div id="history" aria-live="polite"></div><div class="compose-wrap"><form id="compose"><textarea id="message" dir="auto" placeholder="Ask for engineering advice…" maxlength="12000" required></textarea><div class="controls"><label>Mode <select id="mode"><option value="advisory">Advisory (read-only)</option><option value="full_coding">Full coding (Windows user access)</option></select></label><label>Model <select id="model"></select></label><label>Effort <select id="effort"></select></label><span class="spacer"></span><button type="button" id="reconcile" hidden>Reconcile</button><button type="button" id="stop">Stop</button><button type="submit" id="send" class="primary">Send ↑</button></div><div class="composer-status"><span id="state" aria-live="polite"></span><span>Explicit mode · No administrator elevation</span></div></form></div></section></main><script src="/app.js"></script></html>"""
CSS=ui.BASE+"""html,body{height:100%;overflow:hidden}.console-layout{display:grid;grid-template-columns:236px minmax(0,1fr);height:100vh}aside{background:var(--sidebar);padding:17px 10px;border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0}.brand{display:flex;align-items:center;gap:9px;font-weight:650;padding:0 9px 16px}.brand-mark{background:#55466f;color:#e4d6ff;display:grid;place-items:center;width:25px;height:25px;border-radius:6px}.group{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.8px;margin:18px 9px 6px}button,select,textarea{background:var(--panel);border:1px solid var(--line);border-radius:7px;padding:8px 11px}button{cursor:pointer}button:hover:not(:disabled){background:var(--hover)}button:disabled{opacity:.42;cursor:not-allowed}.new-thread{color:var(--fg);text-align:left;font-weight:600;margin:0 4px}.side-info{margin-top:auto;padding:12px 9px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}.side-info p{margin-top:8px}#threads{overflow:auto;flex:1;min-height:0}#threads button{display:block;width:100%;text-align:left;margin:4px 0;background:transparent;border-color:transparent;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#threads button.selected{background:#3c3350;border-color:#514467}.workspace{display:flex;flex-direction:column;min-width:0;height:100vh}header{display:flex;justify-content:space-between;align-items:center;padding:13px 25px;border-bottom:1px solid var(--line)}header h1{font-size:17px;margin-top:3px}.gate-strip{padding:8px 24px;color:var(--muted);font-size:12px;background:#211e2a;border-bottom:1px solid var(--line)}#history{flex:1;overflow:auto;min-height:0;padding:22px max(25px,calc((100% - 810px)/2))}#history article{margin:18px 0 26px;overflow-wrap:anywhere}#history article strong{font-size:13px;color:var(--accent)}#history article p{font-size:11px;color:var(--dim);margin:4px 0 9px}#history pre{font-size:14px;line-height:1.8;font-family:inherit;white-space:pre-wrap;overflow-wrap:anywhere;unicode-bidi:plaintext;margin:0}.compose-wrap{padding:12px 24px 17px;border-top:1px solid var(--line)}#compose{max-width:810px;margin:auto;background:#2b2636;border:1px solid #494154;border-radius:12px;padding:12px}textarea{resize:vertical;min-height:78px;max-height:180px;width:100%;border:0;background:transparent;padding:7px 6px;outline:none;line-height:1.6}.controls{display:flex;align-items:center;gap:9px;flex-wrap:wrap}.controls label{color:var(--muted);font-size:12px;display:flex;gap:6px;align-items:center}.controls select{font-size:12px;padding:6px}.controls button{font-size:12px}.controls .primary{background:#7c6aab;color:white}.spacer{flex:1}.composer-status{display:flex;justify-content:space-between;gap:10px;color:var(--dim);font-size:11px;margin-top:9px}@media(max-width:730px){.console-layout{grid-template-columns:170px minmax(0,1fr)}#history{padding:15px}.compose-wrap{padding:10px}.controls{gap:5px}.composer-status{flex-direction:column}}"""
JS="""'use strict';
const token=location.hash.slice(1);history.replaceState(null,'',location.pathname);
const el=id=>document.getElementById(id),KEY='gateway-pending-request-v2';
let activeThread=null,latest=null,busy=false,catalog={},catalogKey='',defaults={},requestInFlight=false,polling=false,pollAgain=false,historyKey='',threadsKey='',lastState=null,storageOK=true,pending=null,submittedText=null;
try{const value=localStorage.getItem(KEY);if(value){const p=JSON.parse(value);if(!/^[a-f0-9]{32}$/.test(p.id)||!/^[a-f0-9]{64}$/.test(p.digest)||typeof p.thread!=='string'||typeof p.model!=='string'||typeof p.effort!=='string')throw Error('Invalid pending receipt');pending=p;activeThread=p.thread}}catch(e){storageOK=false}
function remember(p){try{localStorage.setItem(KEY,JSON.stringify(p));pending=p;return true}catch(e){storageOK=false;return false}}
function clearPending(){try{localStorage.removeItem(KEY);pending=null}catch(e){storageOK=false}}
async function digest(d){const bytes=new TextEncoder().encode(JSON.stringify(d.mode==="full_coding"?[d.thread,d.model,d.effort,d.message,d.mode]:[d.thread,d.model,d.effort,d.message]));return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),x=>x.toString(16).padStart(2,'0')).join('')}
async function api(path,body){const headers={'X-Gateway-Session':token};const opts={headers,cache:'no-store'};if(body!==undefined){opts.method='POST';headers['Content-Type']='application/json';opts.body=JSON.stringify(body)}const r=await fetch(path,opts);const j=await r.json();if(!r.ok)throw Error(j.error||'Request refused');return j}
function node(tag,text){const n=document.createElement(tag);n.textContent=text;return n}
function efforts(preferred){const m=el('model').value;const values=catalog[m]||[];el('effort').replaceChildren(...values.map(x=>{let o=node('option',x);o.value=x;return o}));if(values.includes(preferred))el('effort').value=preferred;else if(values.includes(defaults[m]))el('effort').value=defaults[m]}
function message(role,text,meta){let a=node('article','');const pre=node('pre',text||'');pre.dir='auto';a.append(node('strong',role),node('p',meta||''),pre);return a}
function choose(t){if(pending&&t!==pending.thread)return;if(t==='new'&&!pending)el('mode').value='advisory';activeThread=t;historyKey='';refresh(true)}
function render(s){
  lastState=s;busy=s.busy;catalog=s.models;defaults=s.model_defaults||{};
  if(pending&&s.pending&&s.pending.id===pending.id&&(s.pending.thread!=='new'||['completed','failed','interrupted','cancelled','blocked','uncertain'].includes(s.pending.state))){
    if(activeThread==='new'&&s.pending.thread!=='new')activeThread=s.pending.thread;
    if(submittedText!==null&&el('message').value===submittedText)el('message').value='';
    submittedText=null;clearPending();pollAgain=true;
  }
  el('gate').textContent=s.live?(s.full_coding?'Advisory + explicit full coding · subscription only':'Live advisory enabled · subscription only'):'Preview · live sending locked until native integration proof passes';
  const key=JSON.stringify([s.threads,activeThread,!!pending]);
  if(key!==threadsKey){threadsKey=key;el('threads').replaceChildren(...s.threads.map(t=>{let b=node('button',t.label);b.className=t.id===activeThread?'selected':'';b.disabled=!!pending&&t.id!==pending.thread;b.onclick=()=>choose(t.id);return b}))}
  const ck=JSON.stringify([catalog,defaults]);if(ck!==catalogKey){catalogKey=ck;const m=pending?.model||el('model').value,e=pending?.effort||el('effort').value;el('model').replaceChildren(...Object.keys(catalog).map(x=>{let o=node('option',x);o.value=x;return o}));if(catalog[m])el('model').value=m;else if(catalog['gpt-6.3-astra'])el('model').value='gpt-6.3-astra';efforts(e)}
  const thread=s.threads.find(t=>t.id===activeThread);if(pending)el('mode').value=pending.mode||'advisory';else if(thread)el('mode').value=thread.mode||'advisory';el('mode').disabled=!!pending||activeThread!=='new'||busy;el('mode').options[1].disabled=!s.full_coding;
  latest=s.active||null;
  const eligible=activeThread==='new'||s.threads.some(t=>t.id===activeThread&&t.can_send!==false);
  el('send').disabled=!s.live||busy||requestInFlight||!storageOK||!eligible||!el('model').value||!el('effort').value||(el('mode').value==='full_coding'&&!s.full_coding);
  el('send').textContent=pending?'Retry identical message':'Send ↑';
  el('stop').disabled=!latest||!['queued','admitted','sending','running','stopping'].includes(latest.state)||requestInFlight;
  el('reconcile').hidden=latest?.state!=='uncertain';el('reconcile').disabled=!(latest?.turn||latest?.recoverable)||requestInFlight;
  el('state').textContent=!storageOK?'Local receipt storage unavailable; sending locked':pending?'Delivery unconfirmed. Retry only the identical message.':latest?latest.state+(latest.error?' · '+latest.error:''):'Ready';
  const hk=JSON.stringify([activeThread,s.selected,s.history,s.requests]);
  if(hk!==historyKey){
    historyKey=hk;let h=el('history');const atBottom=h.scrollHeight-h.scrollTop-h.clientHeight<80;h.replaceChildren();
    if(!activeThread)h.append(node('p','Select a conversation or choose New conversation.'));
    else if(activeThread==='new')h.append(node('p','A new thread is created with the selected session mode only when you send a message.'));
    else if(s.selected===activeThread){
      for(const m of s.history||[])h.append(message(m.role,m.text,m.utc||'Inherited history'));
      for(const r of [...s.requests].reverse())h.append(message('You',r.message,r.updated),message(r.model,r.answer||r.error||r.state,r.effort+' · '+r.state));
    }
    if(atBottom)h.scrollTop=h.scrollHeight;
  }
}
async function refresh(activity=false){
  if(polling){pollAgain=true;return}
  polling=true;const selected=activeThread;
  try{const q=new URLSearchParams();if(selected)q.set('thread',selected);if(pending)q.set('request',pending.id);if(activity)q.set('activity','1');const s=await api('/api/state?'+q);if(selected===activeThread)render(s);else pollAgain=true}
  catch(e){el('gate').textContent=e.message;el('send').disabled=true;el('stop').disabled=true}
  finally{polling=false;if(pollAgain){pollAgain=false;queueMicrotask(()=>refresh())}}
}
el('model').onchange=()=>efforts();el('mode').onchange=()=>{if(lastState)render(lastState)};el('new').onclick=()=>choose('new');el('refresh').onclick=()=>refresh(true);
el('compose').onsubmit=async e=>{
  e.preventDefault();if(requestInFlight||busy||!storageOK||!activeThread||!lastState?.live)return;
  requestInFlight=true;el('send').disabled=true;
  try{
    const d={id:pending?.id||crypto.randomUUID().replaceAll('-',''),thread:activeThread,model:el('model').value,effort:el('effort').value,message:el('message').value,mode:el('mode').value};
    const h=await digest(d);
    if(pending&&pending.digest!==h)throw Error('Reenter the identical pending message, model and conversation; a different request is not allowed.');
    if(!pending&&!remember({id:d.id,digest:h,thread:d.thread,model:d.model,effort:d.effort,mode:d.mode}))throw Error('Cannot save durable request ID');
    submittedText=d.message;await api('/api/send',d);
  }catch(e){el('state').textContent=e.message}
  finally{requestInFlight=false;await refresh(true)}
};
el('stop').onclick=async()=>{if(!latest||requestInFlight)return;requestInFlight=true;try{await api('/api/stop',{id:latest.id})}catch(e){el('state').textContent=e.message}finally{requestInFlight=false;await refresh(true)}};
el('reconcile').onclick=async()=>{if(!latest||latest.state!=='uncertain'||!(latest.turn||latest.recoverable)||requestInFlight)return;requestInFlight=true;try{await api('/api/reconcile',{id:latest.id})}catch(e){el('state').textContent=e.message}finally{requestInFlight=false;await refresh(true)}};
refresh(true);setInterval(refresh,2500);
"""
class Console:
    def __init__(self,journal,runner=native_turn.run,gate=n.live_gate,history=None):
        self.j=journal;self.runner=runner;self.gate=gate;self.history=history or [];self.lock=threading.Lock();self.worker=None;self.cancel=None;self.request_id=None
    def refresh_models(self):
        import workflow
        if self.worker and self.worker.is_alive() or self.j.active():return
        if getattr(self,"catalog_worker",None) and self.catalog_worker.is_alive():return
        if time.monotonic()-getattr(self,"catalog_attempt",-10000)<300:return
        self.catalog_attempt=time.monotonic()
        def refresh():
            rpc=None
            try:
                rpc=native_turn.Transport()
                rpc.request("initialize",{"clientInfo":{"name":"gateway-live-catalog","version":"1"}},seconds=10);rpc.send("initialized",notify=True)
                native_turn.fetch_catalog(rpc)
            except Exception:pass
            finally:
                if rpc:
                    try:native_turn.close_checked(rpc)
                    except Exception:pass
        self.catalog_worker=threading.Thread(target=refresh,daemon=False);self.catalog_worker.start()
    def state(self,thread=None,request=None):
        supervisor=self.j.refresh_supervisor()
        selected=thread or supervisor
        requests=self.j.latest(selected)
        active=self.j.active()
        threads=self.j.list_threads()
        for row in threads:
            row["can_send"]=row["id"]==supervisor or not row["label"].startswith("BRAIN · Astra supervisor")
        history=self.history if selected==n.FORK and supervisor==n.FORK else []
        if selected==supervisor and supervisor!=n.FORK:history=self.synced_history(supervisor)
        turns={r["turn"] for r in requests if r.get("turn")}
        history=[m for m in history if not m.get("turn") or m["turn"] not in turns]
        pending=self.j.get(request) if request else None
        pending={k:pending[k] for k in ("id","thread","state")} if pending else None
        return {"live":bool(self.gate()),"busy":bool(active),"active":active,"selected":selected,"pending":pending,"models":n.model_catalog(),"model_defaults":n.CATALOG_DEFAULTS,"catalog_utc":n.CATALOG_UTC,"full_coding":n.coding_gate(),"supervisor":supervisor,"threads":threads,"requests":requests,"history":history}
    def synced_history(self,supervisor):
        p=self.j.root/"Logs"/"SupervisorSync"/"history.json"
        try:
            import supervisor_sync as sync
            if not local.regular(p):return []
            stat=p.stat();key=(supervisor,stat.st_mtime_ns,stat.st_size)
            if getattr(self,"history_key",None)==key:return self.cached_history
            d=sync.read_json(p,4*1024*1024)
            if d and d.get("thread_id")==supervisor and isinstance(d.get("messages"),list):
                self.history_key=key;self.cached_history=d["messages"][-60:];return self.cached_history
        except (OSError,ValueError,RuntimeError):pass
        return []
    def submit(self,d):
        n.command(d)
        with self.lock:
            old=self.j.get(d["id"])
            if old:return self.j.submit(d)
            if not self.gate():raise RuntimeError("Live integration proof required")
            if n.mode_of(d)=="full_coding" and not n.coding_gate():raise RuntimeError("Full coding proof required")
            if self.worker and self.worker.is_alive():raise RuntimeError("Worker is active")
            result=self.j.submit(d)
            if result["duplicate"]:return result
            self.cancel=threading.Event();self.request_id=d["id"]
            self.worker=threading.Thread(target=self._work,args=(d,self.cancel),daemon=False);self.worker.start()
            return result
    def _work(self,d,cancel):
        try:self.runner(self.j,d,cancel)
        except BaseException:
            # Never retry an uncertain provider send.
            row=self.j.get(d["id"])
            if row and row["state"] in ("sending","running","stopping"):
                self.j.transition(d["id"],{row["state"]},"uncertain",error="Worker stopped; reconcile")
            elif row and row["state"] in ("queued","admitted"):
                self.j.transition(d["id"],{row["state"]},"failed",error="Worker failed before confirmed send")
    def reconcile(self,i):
        if not n.valid_id(i):raise ValueError("Invalid request ID")
        with self.lock:
            if self.worker and self.worker.is_alive():raise RuntimeError("Worker is active")
            row=self.j.get(i)
            if not row or row["state"]!="uncertain":raise ValueError("No uncertain request")
            if not (n.uuid_id(row.get("turn")) or row.get("sent_input_sha")):raise RuntimeError("Provider turn identity unknown; manual review required")
            self.request_id=None;self.cancel=None
            self.worker=threading.Thread(target=native_turn.reconcile,args=(self.j,i),daemon=False);self.worker.start()
            return {"state":"reconciling"}
    def interrupt(self,i):
        if not n.valid_id(i):raise ValueError("Invalid request ID")
        with self.lock:
            row=self.j.get(i)
            if not row:raise ValueError("Unknown request")
            if row["state"] in n.TERMINAL:return {"state":row["state"],"terminal":True}
            if i!=self.request_id or self.cancel is None:raise RuntimeError("No owned active worker; reconcile")
            self.cancel.set();self.j.cancel_queued(i)
            return {"state":"interrupt_requested","terminal":False}
class Server(HTTPServer):
    allow_reuse_address=False
    def __init__(self,addr,console,token):
        self.console=console;self.token=token;self.last_activity=time.monotonic();self.expires=self.last_activity+3000;self.expired_latch=False
        super().__init__(addr,Handler);self.timeout=.5
        self.expected_host="127.0.0.1:"+str(self.server_port)
    def expired(self,now=None):
        now=time.monotonic() if now is None else now
        self.expired_latch=self.expired_latch or now>=self.expires or now-self.last_activity>=900
        return self.expired_latch
    def should_serve(self,now=None):return not self.expired(now) or bool(self.console.worker and self.console.worker.is_alive())
    def get_request(self):
        sock,addr=super().get_request();sock.settimeout(3);return sock,addr
class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.0"
    def log_message(self,*args):pass
    def send_bytes(self,status,data,kind):
        self.send_response(status);self.send_header("Content-Type",kind);self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff");self.send_header("Referrer-Policy","no-referrer");self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy","default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers();self.wfile.write(data)
    def j(self,status,value):self.send_bytes(status,json.dumps(value,ensure_ascii=False).encode(),"application/json; charset=utf-8")
    def host_ok(self):return self.headers.get("Host")==self.server.expected_host and self.client_address[0]=="127.0.0.1"
    def auth(self):return self.host_ok() and secrets.compare_digest(self.headers.get("X-Gateway-Session",""),self.server.token)
    def do_GET(self):
        if not self.host_ok():return self.j(403,{"error":"Host refused"})
        path=urlsplit(self.path)
        static={"/":(HTML,"text/html"),"/style.css":(CSS,"text/css"),"/app.js":(JS,"application/javascript")}
        if path.path in static and not path.query:
            s,k=static[path.path];return self.send_bytes(200,s.encode(),k+"; charset=utf-8")
        if path.path!="/api/state":return self.j(404,{"error":"Unknown route"})
        if not self.auth():return self.j(403,{"error":"Open the private launcher on this PC"})
        q=parse_qs(path.query);t=q.get("thread",[None])[0];request=q.get("request",[None])[0]
        if request is not None and not n.valid_id(request):return self.j(400,{"error":"Invalid request ID"})
        if t not in (None,"new") and not n.uuid_id(t):return self.j(400,{"error":"Invalid thread"})
        if q.get("activity")==["1"] and not self.server.expired():self.server.last_activity=time.monotonic()
        state=self.server.console.state(t,request)
        if self.server.expired():state["live"]=False
        return self.j(200,state)
    def do_POST(self):
        if not self.auth() or self.headers.get("Origin")!="http://"+self.server.expected_host:
            # Bounded drain of a rejected request avoids Windows TCP reset on close.
            # Never decode or execute its body, and never trust an unbounded length.
            try:
                length=int(self.headers.get("Content-Length","0"))
                if 0<length<=MAX_BODY and not self.headers.get("Transfer-Encoding"):self.rfile.read(length)
            except (ValueError,OSError):pass
            return self.j(403,{"error":"Origin or session refused"})
        if self.path not in ("/api/send","/api/stop","/api/reconcile"):return self.j(404,{"error":"Unknown route"})
        if self.headers.get("Content-Type")!="application/json" or self.headers.get("Transfer-Encoding"):return self.j(400,{"error":"Invalid content type"})
        try:
            length=int(self.headers.get("Content-Length","-1"))
            if not 0<length<=MAX_BODY:raise ValueError("Request size")
            d=json.loads(self.rfile.read(length))
            if self.path=="/api/send" and self.server.expired():return self.j(409,{"error":"Session expired; reopen console"})
            self.server.last_activity=time.monotonic()
            if self.path=="/api/send":r=self.server.console.submit(d)
            else:
                if not isinstance(d,dict) or set(d)!={"id"}:raise ValueError("Exact stop fields required")
                r=self.server.console.reconcile(d["id"]) if self.path=="/api/reconcile" else self.server.console.interrupt(d["id"])
            return self.j(200,r)
        except (ValueError,TypeError,RuntimeError) as e:return self.j(409,{"error":str(e)[:220]})
def main():
    local.guard()
    folder=ROOT/"Logs"/"NativeConsole";folder.mkdir(exist_ok=True)
    if not local.regular(folder):raise RuntimeError("Private console path changed")
    token=secrets.token_urlsafe(32)
    j=n.Journal(folder/"journal.sqlite3")
    # Bind first; a second instance must never mark the first instance's requests uncertain.
    c=Console(j);server=Server((HOST,PORT),c,token)
    try:
        j.recover()
        if j.refresh_supervisor()==n.FORK:
            import thread_dashboard
            s=thread_dashboard.collect()
            t=next((x for x in s["threads"] if x["id"]==n.FORK),None)
            if t:c.history=[{k:m[k] for k in ("role","text","utc","turn")} for m in (t["inherited_messages"]+t["messages"])[-60:]]
        launch='<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer"><title>Gateway Native Console</title><h1>Native Console</h1><p>Private link for this running local session. Do not share.</p><a href="http://127.0.0.1:'+str(PORT)+'/#'+html.escape(token,quote=True)+'">Open Native Console</a><p>Live sending stays locked until integration is verified.</p><a href="../Threads/index.html">Full thread history</a>'
        tmp=folder/"index.html.tmp"
        with tmp.open("x",encoding="utf-8") as f:f.write(launch)
        tmp.replace(folder/"index.html")
        while server.should_serve():
            c.refresh_models();server.handle_request()
    finally:
        # Expiry is admission-only: finish owned work, never cancel on a timer.
        if c.worker:c.worker.join(timeout=180)
        if getattr(c,"catalog_worker",None):c.catalog_worker.join(timeout=160)
        server.server_close()
        # Expired links are invalid after server exit; leave no live session token on disk.
        (folder/"index.html").write_text("<!doctype html><meta charset=utf-8><h1>Console stopped</h1><p>Run the fixed Native Console task to start a new local session.</p>",encoding="utf-8")
if __name__=="__main__":
    if sys.argv[1:]:raise SystemExit(2)
    main()
