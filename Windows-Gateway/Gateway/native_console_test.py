import json,tempfile,unittest,threading,uuid,urllib.request,urllib.error,time
from unittest.mock import patch,Mock
from pathlib import Path
import native_console as n
import native_turn as t
import native_console_web as web
TURN="12345678-1234-1234-1234-123456789abc"
CHILD="22345678-1234-1234-1234-123456789abc"
def cmd(thread=n.FORK,**kw):return {"id":uuid.uuid4().hex,"thread":thread,"model":"gpt-6.3-astra","effort":"medium","message":"Test advisory",**kw}
def event(method,**params):return {"method":method,"params":{"threadId":n.FORK,**params}}
class FakeRPC:
    def __init__(self,stop=False):self.stop=stop;self.methods=[];self.events=[event("item/agentMessage/delta",turnId=TURN,delta="Test "),event("turn/completed",turn={"id":TURN,"status":"completed"})];self.terminal="completed"
    def request(self,method,params=None,seconds=None,events=None):
        self.methods.append(method)
        if method=="turn/start":
            assert params["approvalPolicy"]=="never" and params["sandboxPolicy"]["type"]=="readOnly"
            return {"turn":{"id":TURN}}
        if method=="turn/interrupt":
            self.terminal="interrupted"
            self.events=[event("turn/completed",turn={"id":TURN,"status":"interrupted"})]
            return {}
        if method=="thread/read":return {"thread":{"id":n.FORK,"turns":[{"id":TURN,"status":self.terminal,"items":[{"type":"agentMessage","text":"Verified final"}]}]}}
        raise AssertionError(method)
    def event(self,deadline):return self.events.pop(0) if self.events else {}
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);self.root=Path(td.name);self.j=n.Journal(self.root/"journal.sqlite3")
    def admit(self,d):
        self.j.submit(d);self.j.transition(d["id"],{"queued"},"admitted")
    def test_dedup_and_active(self):
        d=cmd();self.assertFalse(self.j.submit(d)["duplicate"]);self.assertTrue(self.j.submit(d)["duplicate"])
        with self.assertRaises(ValueError):self.j.submit({**d,"message":"different"})
        with self.assertRaises(RuntimeError):self.j.submit(cmd())
    def test_protected_and_invalid(self):
        for d in (cmd(n.ORIGINAL),cmd(CHILD),cmd(model="unverified"),cmd(effort="not-an-effort"),cmd(message="")):
            with self.assertRaises(ValueError):self.j.submit(d)
    def test_recovery_no_replay(self):
        d=cmd();self.admit(d);self.j.transition(d["id"],{"admitted"},"sending",thread=n.FORK);self.j.recover()
        self.assertEqual(self.j.get(d["id"])["state"],"uncertain")
        with self.assertRaises(RuntimeError):self.j.submit(cmd())
    def test_protocol_and_final_receipt(self):
        d=cmd();self.admit(d);rpc=FakeRPC()
        t.execute_turn(rpc,self.j,d,n.FORK,threading.Event(),seconds=1)
        self.assertEqual(self.j.get(d["id"])["state"],"completed")
        self.assertEqual(self.j.get(d["id"])["answer"],"Verified final")
        self.assertEqual(rpc.methods,["turn/start","thread/read"])
    def test_new_thread_binding(self):
        d=cmd("new");self.admit(d);self.j.transition(d["id"],{"admitted"},"sending",thread=CHILD)
        self.assertTrue(any(x["id"]==CHILD for x in self.j.list_threads()))
    def test_stop_queued(self):
        d=cmd();self.j.submit(d);self.assertTrue(self.j.cancel_queued(d["id"]));self.assertEqual(self.j.get(d["id"])["state"],"cancelled")
    def test_interrupt_confirmation(self):
        d=cmd();self.admit(d);cancel=threading.Event();rpc=FakeRPC()
        original=rpc.request
        def request(method,params=None,seconds=None,events=None):
            r=original(method,params,seconds,events)
            if method=="turn/start":cancel.set()
            return r
        rpc.request=request
        t.execute_turn(rpc,self.j,d,n.FORK,cancel,seconds=1)
        self.assertEqual(self.j.get(d["id"])["state"],"interrupted")
        self.assertIn("turn/interrupt",rpc.methods)
    def test_http_auth_and_mock_send(self):
        def runner(j,d,cancel):
            j.transition(d["id"],{"queued"},"admitted")
            j.transition(d["id"],{"admitted"},"sending",thread=n.FORK)
            j.transition(d["id"],{"sending"},"running",turn=TURN)
            j.transition(d["id"],{"running"},"completed",answer="Fixture response")
        c=web.Console(self.j,runner,lambda:True,history=[{"role":"assistant","text":"Fixture history","utc":None}])
        server=web.Server(("127.0.0.1",0),c,"fixture-session")
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        base="http://127.0.0.1:"+str(server.server_port)
        def call(path,body=None,auth=True,origin=None):
            h={}
            if auth:h["X-Gateway-Session"]="fixture-session"
            if body is not None:h.update({"Content-Type":"application/json","Origin":origin or base})
            req=urllib.request.Request(base+path,headers=h,data=json.dumps(body).encode() if body is not None else None)
            try:
                with urllib.request.urlopen(req,timeout=3) as r:return r.status,json.load(r)
            except urllib.error.HTTPError as e:
                with e:return e.code,json.load(e)
        self.assertEqual(call("/api/state",auth=False)[0],403)
        self.assertEqual(call("/api/send",cmd(),origin="https://example.invalid")[0],403)
        self.assertEqual(call("/api/state")[1]["history"][0]["text"],"Fixture history")
        d=cmd();self.assertEqual(call("/api/send",d)[0],200)
        c.worker.join(3);self.assertFalse(c.worker.is_alive())
        self.assertEqual(call("/api/state")[1]["requests"][0]["answer"],"Fixture response")
        self.assertTrue(call("/api/send",d)[1]["duplicate"])
    def test_live_gate_closed(self):
        self.assertFalse(n.live_gate(self.root));c=web.Console(self.j,gate=lambda:False)
        with self.assertRaises(RuntimeError):c.submit(cmd())
        self.assertEqual(self.j.latest(),[])
    def test_exact_reconciliation_and_unknown_preserved(self):
        d=cmd();self.admit(d);self.j.transition(d["id"],{"admitted"},"sending",thread=n.FORK)
        self.j.transition(d["id"],{"sending"},"running",turn=TURN);self.j.recover()
        self.assertFalse(self.j.reconcile_verified(d["id"],n.FORK,CHILD,"completed","wrong"))
        self.assertEqual(self.j.get(d["id"])["state"],"uncertain")
        self.assertTrue(self.j.reconcile_verified(d["id"],n.FORK,TURN,"completed","verified"))
        self.assertFalse(self.j.reconcile_verified(d["id"],n.FORK,TURN,"completed","second"))
        self.assertIsNone(self.j.active())
    def test_admission_before_send_recover_blocked(self):
        d=cmd();self.admit(d);self.j.recover()
        self.assertEqual(self.j.get(d["id"])["state"],"blocked")
    def test_selected_history_and_global_active(self):
        first=cmd();self.admit(first)
        self.j.transition(first["id"],{"admitted"},"sending",thread=n.FORK);self.j.transition(first["id"],{"sending"},"running",turn=TURN);self.j.transition(first["id"],{"running"},"completed",answer="one")
        for k in range(35):
            d=cmd("new");self.admit(d)
            tid=str(uuid.uuid4());self.j.transition(d["id"],{"admitted"},"sending",thread=tid);self.j.transition(d["id"],{"sending"},"running",turn=str(uuid.uuid4()));self.j.transition(d["id"],{"running"},"completed",answer="other")
        active=cmd("new");self.j.submit(active)
        c=web.Console(self.j,gate=lambda:True,history=[{"role":"assistant","text":"one","utc":None,"turn":TURN},{"role":"assistant","text":"inherited","utc":None,"turn":"old"}])
        v=c.state(n.FORK,first["id"])
        self.assertEqual([r["id"] for r in v["requests"]],[first["id"]])
        self.assertEqual(v["active"]["id"],active["id"]);self.assertTrue(v["busy"])
        self.assertEqual(v["pending"]["id"],first["id"]);self.assertEqual([m["text"] for m in v["history"]],["inherited"])
    def test_expiry_drains_worker(self):
        c=web.Console(self.j,gate=lambda:True);server=web.Server(("127.0.0.1",0),c,"fixture-session");self.addCleanup(server.server_close)
        c.worker=Mock();c.worker.is_alive.return_value=True
        self.assertTrue(server.should_serve(server.expires+1));self.assertTrue(server.expired())
        server.last_activity=time.monotonic();self.assertTrue(server.expired())
        c.worker.is_alive.return_value=False;self.assertFalse(server.should_serve())
    def test_unverified_cleanup_preserves_resource(self):
        d=cmd();self.j.submit(d)
        with patch.object(t.n,"live_gate",return_value=True),patch.object(t.local,"guard"),patch.object(t.workflow,"resources",return_value={"ram_available_gib":2}),patch.object(t.life,"begin",return_value={"acquired":True,"run_id":"run","reservation_id":"token"}),patch.object(t.life,"complete") as complete,patch.object(t,"advisory_transport",side_effect=t.CleanupUncertain("unverified")):
            t.run(self.j,d,threading.Event())
            complete.assert_not_called()
        self.assertEqual(self.j.get(d["id"])["state"],"blocked")
    def test_read_only_reconcile_exact_turn(self):
        d=cmd();self.admit(d);self.j.transition(d["id"],{"admitted"},"sending",thread=n.FORK);self.j.transition(d["id"],{"sending"},"running",turn=TURN);self.j.recover()
        rpc=Mock();rpc.close.return_value=True
        rpc.request.side_effect=lambda m,p,**kw: {"thread":{"id":n.FORK,"cwd":str(t.BRAIN),"status":{"type":"idle"},"turns":[{"id":TURN,"status":"completed","items":[{"type":"agentMessage","text":"actual"}]}]}} if m=="thread/read" else {}
        with patch.object(t.local,"guard"),patch.object(t.workflow,"resources",return_value={"ram_available_gib":2}),patch.object(t.life,"begin",return_value={"acquired":True,"run_id":"run","reservation_id":"token"}),patch.object(t.life,"complete"),patch.object(t,"Transport",return_value=rpc):
            self.assertTrue(t.reconcile(self.j,d["id"]))
        self.assertEqual(self.j.get(d["id"])["answer"],"actual")
        self.assertEqual([a.args[0] for a in rpc.request.call_args_list],["initialize","thread/read"])
if __name__=="__main__":unittest.main(verbosity=2)
