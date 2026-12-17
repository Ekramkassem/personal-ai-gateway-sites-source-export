"""Staged consolidated V8 agent: scoped files, authenticated execution jobs, bounded diagnostics and singleton."""
import argparse
import datetime as dt
import getpass
import json
import os
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

DEFAULT_BASE="https://gateway-remote-probe.lilacstoat8192.chatgpt.site/api/v1"
CLOUDFLARE_BASE="https://personal-ai-gateway.sharmayoussef.workers.dev/api/v1"
BASE=os.environ.get("GATEWAY_REMOTE_PROBE_BASE",DEFAULT_BASE).rstrip("/")
if BASE not in {DEFAULT_BASE,CLOUDFLARE_BASE}:raise ValueError("Unapproved Gateway origin")
DEVICE="yosif-pc"
ENDPOINTS={"register","heartbeat","poll","result","status","self-test"}
CAP=65536
HOME=Path(os.environ.get("LOCALAPPDATA",str(Path.home())))/"PersonalAIGateway"/"RemoteProbe"
CREDS=HOME/"credentials.dpapi"
STATE=HOME/"state.json"
DIAGNOSTICS=HOME/"diagnostics.json"
EVENTS=[]
def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()
def private_dir():
    for p in (HOME,*HOME.parents):
        if p.exists() and (p.is_symlink() or getattr(p.stat(),"st_file_attributes",0)&1024):
            raise ValueError("Reparse point refused")
    HOME.mkdir(parents=True,exist_ok=True)
def atomic(path,raw):
    tmp=path.with_name(path.name+"."+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("xb") as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if tmp.exists():tmp.unlink()
def validate_credentials(v):
    if not isinstance(v,dict) or set(v)!={"site","device"}:raise ValueError("Credential format")
    token=v["site"];key=v["device"]
    if not isinstance(token,str) or not 1<=len(token)<=8192 or not token.isascii() or any(ord(x)<33 or ord(x)>126 for x in token):raise ValueError("Invalid service credential")
    if not isinstance(key,str) or not re.fullmatch("[0-9a-f]{64}",key):raise ValueError("Invalid device key")
    return v
def load():
    import win32crypt
    private_dir()
    if CREDS.is_symlink() or CREDS.stat().st_size>32768:raise ValueError("Credential file invalid")
    _,raw=win32crypt.CryptUnprotectData(CREDS.read_bytes(),None,None,None,1)
    return validate_credentials(json.loads(raw))
def provision():
    import win32crypt
    private_dir()
    if CREDS.exists():raise ValueError("Credentials already provisioned; refusing overwrite")
    if not sys.stdin.isatty():raise ValueError("Provision in a private interactive Windows terminal")
    site=getpass.getpass("Site service token (hidden): ").strip()
    v=validate_credentials({"site":site,"device":secrets.token_hex(32)})
    # Persist before registration so a lost acknowledgment cannot lose the device key.
    raw=win32crypt.CryptProtectData(json.dumps(v).encode(),"Gateway Remote Probe",None,None,None,1)
    atomic(CREDS,raw)
    Bridge(v).call("register",{})
    print("Registration accepted. Credentials encrypted for current Windows user.")
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return None
class Bridge:
    def __init__(self,credentials):
        self.credentials=validate_credentials(credentials)
        self.opener=urllib.request.build_opener(NoRedirect(),urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        self.clock=ServerClock()
    def call(self,endpoint,body):
        if endpoint not in ENDPOINTS or not isinstance(body,dict) or "device_id" in body:raise ValueError("Invalid endpoint request")
        raw=json.dumps({"device_id":DEVICE,**body},ensure_ascii=False).encode()
        if len(raw)>CAP:raise ValueError("Request too large")
        headers={
            "Content-Type":"application/json",
            "User-Agent":"Personal-AI-Gateway/8.0",
            "X-Device-Key":self.credentials["device"]}
        if BASE==DEFAULT_BASE:
            headers["OAI-Sites-Authorization"]="Bearer "+self.credentials["site"]
        request=urllib.request.Request(BASE+"/"+endpoint,data=raw,method="POST",headers=headers)
        started=time.monotonic()
        with self.opener.open(request,timeout=8) as response:
            result=response.read(CAP+1)
            if len(result)>CAP:raise ValueError("Response too large")
        received=time.monotonic()
        value=json.loads(result)
        if not isinstance(value,dict):raise ValueError("Invalid response")
        if "server_timestamp" in value:
            self.clock.observe(value["server_timestamp"],started,received)
        return value
    def server_now(self):
        return self.clock.now()
    def deadline(self,timestamp):
        return self.clock.deadline(timestamp.isoformat() if isinstance(timestamp,dt.datetime) else timestamp)
    def monotonic(self):
        return time.monotonic()
def iso(value):
    if not isinstance(value,str) or len(value)>64:raise ValueError("Timestamp")
    t=dt.datetime.fromisoformat(value.replace("Z","+00:00"))
    if t.tzinfo is None:raise ValueError("Missing timezone")
    return t
class ServerClock:
    """Server-authoritative UTC estimate anchored to monotonic time, never local wall clock."""
    def __init__(self):
        self.server_at_receipt=None
        self.received_monotonic=None
    def observe(self,server_timestamp,request_started,response_received):
        server=iso(server_timestamp).astimezone(dt.timezone.utc)
        rtt=float(response_received)-float(request_started)
        if rtt<0 or rtt>8.5:raise ValueError("Server clock sample RTT invalid")
        # server_timestamp is sampled when the Worker receives the request.
        # Adding the full RTT is conservative: it can expire a lease early,
        # but cannot extend it because of client/server clock skew.
        candidate=server+dt.timedelta(seconds=rtt)
        if self.server_at_receipt is not None:
            previous=self.now(float(response_received))
            if candidate<previous:candidate=previous
        self.server_at_receipt=candidate
        self.received_monotonic=float(response_received)
    def now(self,monotonic_now=None):
        if self.server_at_receipt is None or self.received_monotonic is None:
            raise ValueError("Server clock sample unavailable")
        current=time.monotonic() if monotonic_now is None else float(monotonic_now)
        elapsed=current-self.received_monotonic
        if elapsed<0:raise ValueError("Monotonic clock moved backwards")
        return self.server_at_receipt+dt.timedelta(seconds=elapsed)
    def deadline(self,timestamp,monotonic_now=None):
        current=time.monotonic() if monotonic_now is None else float(monotonic_now)
        remaining=(iso(timestamp)-self.now(current)).total_seconds()
        return current+max(0.0,remaining)

def echo(job,now=None):
    # Strict allowlist: even a malicious server cannot request a command or file.
    if not isinstance(job,dict) or job.get("type")!="ping":raise ValueError("Unsupported job")
    jid=job.get("job_id");lease=job.get("lease");challenge=job.get("challenge")
    if not isinstance(jid,str) or str(uuid.UUID(jid))!=jid:raise ValueError("Invalid job id")
    if not isinstance(lease,str) or not 1<=len(lease)<=512:raise ValueError("Invalid lease")
    if not isinstance(challenge,str) or not 1<=len(challenge)<=256:raise ValueError("Invalid challenge")
    if not isinstance(now,dt.datetime) or now.tzinfo is None:
        raise ValueError("Server clock sample unavailable")
    now=now.astimezone(dt.timezone.utc)
    if min(iso(job.get("lease_until")),iso(job.get("expires_at")))<=now:raise ValueError("Expired job")
    return {"job_id":jid,"lease":lease,"challenge":challenge}
def job_payload(job,now=None):
    if isinstance(job,dict) and job.get("type")=="ping":
        return echo(job,now)
    if not isinstance(job,dict) or job.get("type")!="operation":
        raise ValueError("Unsupported job type")
    if set(job)!={"type","job_id","lease","lease_until","expires_at","operation","args"}:
        raise ValueError("Invalid operation envelope")
    import remote_operations
    validated=echo({**job,"type":"ping","challenge":"operation-validation"},now)
    if not isinstance(job["operation"],str) or not isinstance(job["args"],dict):
        raise ValueError("Operation format")
    import remote_unified_operations_v8_gemini_candidate as collaboration
    op=job["operation"];args=job["args"]
    if op in collaboration.FIELDS:
        result=collaboration.result(validated["job_id"],op,args)
    else:
        result=remote_operations.result(op,args)
        if op=="capabilities" and result.get("ok"):
            result["data"].update(protocol=8,collaboration={"scope":"RemoteCollaboration/store", "operations":{k:list(v) for k,v in collaboration.FIELDS.items()}, "mutations":sorted(collaboration.MUTATIONS),"chunk_bytes":collaboration.CHUNK,"max_artifact_bytes":collaboration.c.MAX_BYTES,"automatic_replay":False})
    payload={"job_id":validated["job_id"],"lease":validated["lease"],"result":result}
    return payload

def report(status,**kw):
    # Never save tokens, lease, challenge, request body or response.
    atomic(STATE,json.dumps({"state":status,"device_id":DEVICE,"gateway_api_base":BASE,"utc":utc(),**kw}).encode())
def diagnostic(event,job=None,error=None,now=None):
    # No raw inputs, file names, data, credentials, leases, or response bodies.
    client_utc=utc()
    if isinstance(now,dt.datetime) and now.tzinfo is not None:
        row={"utc":now.astimezone(dt.timezone.utc).isoformat(),"client_utc":client_utc,"clock_source":"server_timestamp+monotonic","event":event}
    else:
        row={"utc":client_utc,"clock_source":"client_local","event":event}
        if now is not None:row["server_clock_invalid"]=True
    if isinstance(job,dict):
        jid=job.get("job_id")
        if isinstance(jid,str) and re.fullmatch(r"[0-9a-f-]{36}",jid):row["job_id"]=jid
        row["type"]=job.get("type") if job.get("type") in ("ping","operation") else "unknown"
        if now is None:
            row["server_clock_unavailable"]=True
        else:
            for name in ("lease_until","expires_at"):
                try:row[name+"_remaining_ms"]=round((iso(job.get(name))-now).total_seconds()*1000)
                except (TypeError,ValueError,OverflowError):row[name+"_invalid"]=True
        if row["type"]=="operation":
            row["envelope_exact"]=set(job)=={"type","job_id","lease","lease_until","expires_at","operation","args"}
    if error is not None:
        row["error_type"]=type(error).__name__
        code=getattr(error,"code",None)
        if type(code)==int:row["http_status"]=code
        # Only fixed validation labels from our own exceptions.
        if type(error) is ValueError and str(error) in ("Unsupported job type","Invalid operation envelope","Invalid job id","Invalid lease","Invalid challenge","Expired job","Timestamp","Missing timezone","Operation format","Invalid result receipt"):
            row["reason"]=str(error)
    EVENTS.append(row)
    del EVENTS[:-120]
    try:atomic(DIAGNOSTICS,json.dumps(EVENTS).encode())
    except OSError:pass

def deliver(bridge,job,answer):
    # Reuse the exact computed result during the same lease. On an ambiguous
    # POST, query status; do not rerun the operation to recover an ACK.
    deadline=min(iso(job["lease_until"]),iso(job["expires_at"]))
    deadline_monotonic=bridge.deadline(deadline)
    for attempt in range(2):
        if bridge.monotonic()>=deadline_monotonic:
            diagnostic("delivery_deadline",job,now=bridge.server_now());return False
        try:
            receipt=bridge.call("result",answer)
            if receipt.get("job_id")!=answer["job_id"] or receipt.get("status")!="completed":
                raise ValueError("Invalid result receipt")
            diagnostic("result_ack",job,now=bridge.server_now());return True
        except (OSError,ValueError) as exc:
            diagnostic("result_error",job,exc,now=bridge.server_now())
            try:
                status=bridge.call("status",{"job_id":answer["job_id"]})
                if status.get("job_id")==answer["job_id"] and status.get("status")=="completed":
                    diagnostic("ack_recovered",job,now=bridge.server_now());return True
                if status.get("status")=="expired":return False
            except (OSError,ValueError) as exc2:diagnostic("status_error",job,exc2,now=bridge.server_now())
            if getattr(exc,"code",None) in (400,401,403,409,422):return False
    return False

def singleton():
    import msvcrt
    private_dir()
    f=(HOME/"agent.lock").open("a+b")
    try:
        if f.seek(0,os.SEEK_END)==0:
            f.write(b"0");f.flush()
        f.seek(0)
        msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        return f
    except OSError:
        f.close()
        return None

def run():
    lock=singleton()
    if lock is None:
        return
    try:run_owned()
    finally:lock.close()

def run_owned():
    bridge=Bridge(load())
    registered=False;heartbeat=0;delay=3
    while True:
        try:
            if not registered:
                bridge.call("register",{});registered=True;heartbeat=0
            if time.monotonic()>=heartbeat:
                bridge.call("heartbeat",{});heartbeat=time.monotonic()+20
                report("online",server_clock=bridge.server_now().isoformat(),clock_source="server_timestamp+monotonic")
            v=bridge.call("poll",{})
            if "job" not in v:raise ValueError("Invalid poll")
            if v["job"] is not None:
                job=v["job"]
                server_now=bridge.server_now()
                diagnostic("claimed",job,now=server_now)
                try:answer=job_payload(job,now=server_now)
                except (TypeError,ValueError,OverflowError) as exc:
                    diagnostic("rejected_job",job,exc,now=server_now)
                    report("rejected_job",server_clock=server_now.isoformat(),clock_source="server_timestamp+monotonic");time.sleep(3);continue
                if deliver(bridge,job,answer):report("online",last_job=answer["job_id"],server_clock=bridge.server_now().isoformat(),clock_source="server_timestamp+monotonic")
                else:report("result_unconfirmed",server_clock=bridge.server_now().isoformat(),clock_source="server_timestamp+monotonic")
            delay=3;time.sleep(3)
        except (OSError,ValueError,urllib.error.HTTPError) as exc:
            registered=False
            diagnostic("transport_error",error=exc)
            report("disconnected",error=type(exc).__name__,http_status=getattr(exc,"code",None))
            time.sleep(delay+secrets.randbelow(3));delay=min(60,delay*2)
def main():
    a=argparse.ArgumentParser();a.add_argument("--provision",action="store_true");a.add_argument("--check",action="store_true")
    options=a.parse_args()
    try:
        if options.provision:provision()
        elif options.check:
            bridge=Bridge(load());bridge.call("register",{});bridge.call("heartbeat",{});print("Authenticated registration and heartbeat accepted.")
        elif not CREDS.exists():
            private_dir();report("awaiting_provisioning")
        else:run()
        return 0
    except Exception as exc:
        # Never emit exception messages containing request details.
        if sys.stdout is not None:print("Gateway Remote Probe:",type(exc).__name__,getattr(exc,"code",""))
        return 1
if __name__=="__main__":raise SystemExit(main())
