import unittest,tempfile,uuid
from pathlib import Path
from unittest.mock import patch
import dispatch_journal as d
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);p=Path(td.name)
        for obj,k,v in [(d.plans,"DB",p/"plans.sqlite3"),(d.coord,"DB",p/"coord.sqlite3"),(d.w,"resources",lambda:{"ram_available_gib":3,"disk_free_gib":5})]:
            a=patch.object(obj,k,v);a.start();self.addCleanup(a.stop)
        self.i=uuid.uuid4().hex;self.p=d.preview(d.PROFILE,self.i);self.h=self.p["digest"]
    def prepare(self):return d.prepare(d.PROFILE,self.i,self.h)
    def hold(self,i=None):
        i=i or self.i
        return d.coord.claim("dispatch-"+i,["heavy-work"],db=d.coord.DB)["reservation_id"]
    def begin(self):
        self.prepare();self.token=self.hold();return d.begin(self.i,self.h,self.token,True)
    def report(self,state="completed",**kw):
        r={"client_request_id":self.p["connector_launch"]["clientRequestId"],"thread_id":"thread:example","run_id":"run:example","state":state,"provider":"codex","requested_model":d.MODEL,"executed_model":d.MODEL if state=="completed" else None,"result":{"missing":2,"complete":False} if state=="completed" else None,"usage":None}
        return {**r,**kw}
    def test_preview_and_idempotent_prepare(self):
        self.assertEqual(self.prepare(),self.prepare())
        self.assertFalse(self.p["local_network_dispatch"])
        with self.assertRaises(ValueError):d.prepare(d.PROFILE,self.i,"wrong")
        with self.assertRaises(ValueError):d.preview("arbitrary",self.i)
    def test_uncertain_launch_never_reissued(self):
        first=self.begin();self.assertTrue(first["launch_allowed"])
        second=d.begin(self.i,self.h,self.token,True)
        self.assertFalse(second["launch_allowed"]);self.assertTrue(second["reconcile_only"])
        self.assertNotIn("connector_launch",second)
    def test_must_hold_own_reservation(self):
        self.prepare()
        token=d.coord.claim("other",["heavy-work"],db=d.coord.DB)["reservation_id"]
        with self.assertRaises(ValueError):d.begin(self.i,self.h,token,True)
        self.assertEqual(d.status(self.i)["state"],"prepared")
    def test_catalog_and_floor(self):
        self.prepare();token=self.hold()
        with self.assertRaises(ValueError):d.begin(self.i,self.h,token,False)
        with patch.object(d.w,"resources",return_value={"ram_available_gib":1.2,"disk_free_gib":1.9}):
            self.assertEqual(d.begin(self.i,self.h,token,True)["deferred"],"disk_floor")
        self.assertEqual(d.status(self.i)["state"],"prepared")
    def test_accepted_and_complete_idempotent(self):
        self.begin();self.assertEqual(d.record(self.i,self.h,self.report("accepted"))["state"],"accepted")
        r=d.record(self.i,self.h,self.report())
        self.assertEqual(r["state"],"completed");self.assertEqual(d.record(self.i,self.h,self.report()),r)
        self.assertIsNone(r["receipt"]["usage"])
    def test_lost_launch_reply_reconciled(self):
        self.begin();self.assertEqual(d.record(self.i,self.h,self.report())["state"],"completed")
    def test_mismatched_run_rejected(self):
        self.begin();d.record(self.i,self.h,self.report("accepted"))
        with self.assertRaises(ValueError):d.record(self.i,self.h,self.report(run_id="run:other"))
        self.assertEqual(d.status(self.i)["state"],"accepted")
    def test_wrong_model_or_result_needs_review(self):
        self.begin();self.assertEqual(d.record(self.i,self.h,self.report(executed_model="different"))["state"],"needs_review")
    def test_wrong_result_needs_review(self):
        self.begin();self.assertEqual(d.record(self.i,self.h,self.report(result={"missing":3,"complete":False}))["state"],"needs_review")
    def test_no_second_unresolved_dispatch(self):
        self.begin();d.coord.finish(self.token,db=d.coord.DB)
        other=uuid.uuid4().hex;p=d.preview(d.PROFILE,other);d.prepare(d.PROFILE,other,p["digest"])
        token=self.hold(other)
        self.assertEqual(d.begin(other,p["digest"],token,True)["deferred"],"unresolved_dispatch")
    def test_cancel_only_prepared(self):
        self.prepare();self.assertEqual(d.cancel_prepared(self.i,self.h)["state"],"cancelled")
        with self.assertRaises(ValueError):d.record(self.i,self.h,self.report())
    def test_cannot_cancel_uncertain(self):
        self.begin()
        with self.assertRaises(ValueError):d.cancel_prepared(self.i,self.h)
    def test_wrong_route_and_invalid_usage(self):
        self.begin()
        for report in (self.report(provider="other"),self.report(usage={"input_tokens":-1}),self.report(usage={"input_tokens":1,"cached_input_tokens":2}),self.report(client_request_id="other")):
            with self.assertRaises(ValueError):d.record(self.i,self.h,report)
        self.assertEqual(d.status(self.i)["state"],"sending")
    def test_reported_tokens_not_estimated(self):
        self.begin();r=d.record(self.i,self.h,self.report(usage={"input_tokens":10,"output_tokens":3}))
        self.assertEqual(r["receipt"]["usage"],{"input_tokens":10,"output_tokens":3})
        self.assertIn("not independently authenticated",r["receipt_authentication"])
    def test_terminal_not_overwritten(self):
        self.begin();d.record(self.i,self.h,self.report("failed"))
        with self.assertRaises(ValueError):d.record(self.i,self.h,self.report())
if __name__=="__main__":unittest.main(verbosity=2)
