"""Synthetic protocol timing regressions; no provider or OS operations."""
import unittest,threading
import native_turn as t
TID="33333333-3333-4333-8333-333333333333"
TURN="44444444-4444-4444-8444-444444444444"
CMD={"id":"a"*32,"thread":"new","model":"gpt-6-luna","effort":"low","message":"fixture"}
def event(method,status=None,tid=TID,turn=TURN):
    return {"method":method,"params":{"threadId":tid,"turn":{"id":turn,"status":status}}}
class Journal:
    def __init__(self):self.state="admitted";self.states=[]
    def transition(self,i,prior,state,**fields):
        if self.state not in prior:return False
        self.state=state;self.states.append((state,fields));return True
class RPC:
    def __init__(self,events,terminal="interrupted",refuse=False,cancel=None):
        self.events=list(events);self.terminal=terminal;self.refuse=refuse;self.cancel=cancel;self.methods=[];self.started=False
    def event(self,deadline):
        if not self.events:raise AssertionError("Unexpected extra read")
        e=self.events.pop(0)
        if e["method"]=="turn/started" and e["params"]["threadId"]==TID and e["params"]["turn"]["id"]==TURN:self.started=True
        return e
    def request(self,m,p,seconds=20,events=None):
        self.methods.append(m)
        if m=="turn/start":
            if self.cancel:self.cancel.set()
            return {"turn":{"id":TURN,"status":"inProgress"}}
        if m=="turn/interrupt":
            assert self.started,"Interrupt sent before start event"
            if self.refuse:raise t.refusal(m,{"code":-32602,"message":"No active turn"})
            return {}
        if m=="thread/read":
            return {"thread":{"id":TID,"turns":[{"id":TURN,"status":self.terminal,"items":[{"type":"agentMessage","text":"verified fixture"}]}]}}
        raise AssertionError(m)
class Tests(unittest.TestCase):
    def run_case(self,events,terminal="interrupted",refuse=False,cancel=True):
        flag=threading.Event();rpc=RPC(events,terminal,refuse,flag if cancel else None);j=Journal()
        t.execute_turn(rpc,j,CMD,TID,flag,seconds=2)
        return rpc,j
    def test_wait_for_matching_started(self):
        rpc,j=self.run_case([event("turn/started",tid="foreign"),event("turn/started"),event("turn/completed","interrupted")])
        self.assertEqual(rpc.methods,["turn/start","turn/interrupt","thread/read"]);self.assertEqual(j.state,"interrupted")
    def test_completion_before_start_never_interrupt(self):
        rpc,j=self.run_case([event("turn/completed","completed")],"completed")
        self.assertNotIn("turn/interrupt",rpc.methods);self.assertEqual(j.state,"completed")
    def test_refused_stop_drains_completion(self):
        rpc,j=self.run_case([event("turn/started"),event("turn/completed","completed")],"completed",True)
        self.assertEqual(j.state,"completed");self.assertEqual(rpc.methods.count("turn/start"),1)
    def test_normal_send(self):
        rpc,j=self.run_case([event("turn/started"),event("turn/completed","completed")],"completed",cancel=False)
        self.assertEqual(j.state,"completed");self.assertNotIn("turn/interrupt",rpc.methods)
    def test_terminal_mismatch_refused(self):
        with self.assertRaises(t.RPCError):self.run_case([event("turn/started"),event("turn/completed","interrupted")],"completed")
    def test_pre_cancel(self):
        flag=threading.Event();flag.set();rpc=RPC([]);j=Journal()
        t.execute_turn(rpc,j,CMD,TID,flag)
        self.assertEqual(rpc.methods,[]);self.assertEqual(j.state,"cancelled")
    def test_refusal_classification(self):
        e=t.refusal("thread/read",{"code":-32602,"message":"Thread not yet materialized PRIVATE FIXTURE"})
        self.assertEqual(e.category,"not_materialized");self.assertNotIn("PRIVATE",str(e))
    def test_isolation_rejects_tools(self):
        required=("apps","plugins","shell_tool","request_permissions_tool","hooks","memories","node_repl","js_repl")
        config={"features":dict.fromkeys(required,False),"mcp_servers":{"test":{"enabled":False}}}
        server={"name":"test","tools":{},"resources":[],"resourceTemplates":[]}
        self.assertTrue(t.verify_isolation({"data":[server]},config))
        with self.assertRaises(t.RPCError):t.verify_isolation({"data":[{**server,"resources":[{}]}]},config)
    def test_cleanup_failure_classification(self):
        from unittest.mock import Mock
        for failure in (False,OSError("fixture")):
            rpc=Mock()
            if isinstance(failure,Exception):rpc.close.side_effect=failure
            else:rpc.close.return_value=failure
            with self.assertRaises(t.CleanupUncertain):t.close_checked(rpc)
        rpc=Mock();rpc.close.return_value=True;t.close_checked(rpc)
if __name__=="__main__":unittest.main(verbosity=2)
