"""Synthetic regression tests: no network, no host mutations outside temporary directory."""
import tempfile,unittest,json,os,time
from pathlib import Path
import reliable_execution as r
from unittest.mock import patch
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.base=self.root/"jobs";self.l=r.Ledger(self.base,self.root)
    def req(self,i=1,op="probe",**kw):return {"id":f"{i:032x}","operation":op,**kw}
    def runjob(self,v,handler=None):
        with r.exclusive(self.base/"worker.lock",self.root):return self.l.execute(v,handler)
    def test_ack_before_work(self):
        v=self.req()
        def handler(req,b):
            p=r.read_json(self.base/"receipts"/(v["id"]+".json"),self.root,8192)
            self.assertEqual(p["state"],"running");self.assertEqual(p["starts"],1)
            self.assertTrue(p["accepted_utc"]);return {"fixture":True}
        a=self.runjob(v,handler);self.assertEqual(a["state"],"completed")
    def test_duplicate_lost_ack_and_result(self):
        v=self.req();calls=[]
        a=self.runjob(v,lambda *x:calls.append(1) or {"done":True})
        (self.base/"receipts"/(v["id"]+".json")).unlink()
        b=self.runjob(v,lambda *x:calls.append(2) or {})
        self.assertEqual(calls,[1]);self.assertEqual(a["digest"],b["digest"]);self.assertEqual(b["starts"],1)
        self.assertEqual(b["state"],"completed")
    def test_conflicting_input(self):
        v=self.req();a=self.runjob(v)
        x=self.runjob(self.req(op="workspace_status"))
        self.assertEqual(x["status"],"conflicting_input_refused")
        self.assertEqual(self.l.receipt(v["id"])["digest"],a["digest"])
    def test_crash_unknown_never_replay(self):
        v=self.req()
        def crash(*x):raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.runjob(v,crash)
        self.assertEqual(self.l.receipt(v["id"])["state"],"running")
        with r.exclusive(self.base/"worker.lock",self.root):self.l.recover()
        self.assertEqual(self.runjob(v,lambda *x:self.fail("replayed"))["state"],"unknown")
        self.assertEqual(self.l.receipt(v["id"])["starts"],1)
    def test_failed_no_retry(self):
        v=self.req()
        def fail(*x):raise TimeoutError()
        a=self.runjob(v,fail)
        self.assertEqual(a["state"],"failed");self.assertEqual(a["result"]["error_type"],"TimeoutError")
        self.assertEqual(self.runjob(v,lambda *x:self.fail("replayed"))["starts"],1)
    def test_deadline(self):
        b=r.Budget(-1)
        with self.assertRaises(TimeoutError):b.check()
    def test_receipt_size(self):
        a=self.runjob(self.req(),lambda *x:{"data":"x"*5000})
        self.assertEqual(a["state"],"failed")
        self.assertLessEqual((self.base/"receipts"/(a["id"]+".json")).stat().st_size,8192)
    def test_reject_unapproved_fields(self):
        for v in [self.req(command="whoami"),self.req(op="shell"),self.req(op="transport_observation",channel="unknown",outcome="success")]:
            with self.assertRaises(ValueError):self.runjob(v)
    def test_breaker_two_distinct_stalls(self):
        a=self.req(1,"transport_observation",channel="sentinelx",outcome="stall")
        self.runjob(a);self.runjob(a)
        self.assertEqual(self.l.route("sentinelx")["consecutive_stalls"],1)
        self.runjob(self.req(2,"transport_observation",channel="sentinelx",outcome="stall"))
        self.assertEqual(self.l.route("sentinelx")["state"],"open")
        self.assertEqual(self.l.route("desktop_commander")["state"],"closed")
        self.runjob(self.req(3,"transport_observation",channel="sentinelx",outcome="success"))
        self.assertEqual(self.l.route("sentinelx")["state"],"open")
        future=time.time()+121
        self.assertEqual(self.l.route("sentinelx",future)["state"],"probe_only")
        with patch.object(r.time,"time",return_value=future):self.runjob(self.req(4,"transport_observation",channel="sentinelx",outcome="success"))
        self.assertEqual(self.l.route("sentinelx")["state"],"closed")
    def test_drain_and_invalid_input(self):
        v=self.req();p=self.base/"inbox"/(v["id"]+".json");p.write_text(json.dumps(v))
        bad=self.base/"inbox"/(self.req(2)["id"]+".json");bad.write_text("{")
        self.l.drain();self.assertFalse(p.exists());self.assertTrue(bad.exists())
        self.assertEqual(self.l.receipt(v["id"])["state"],"completed");self.assertIsNone(self.l.receipt(bad.stem))
    def test_lock(self):
        with r.exclusive(self.base/"worker.lock",self.root):
            with self.assertRaises(OSError):
                with r.exclusive(self.base/"worker.lock",self.root):pass
    def test_path_scope(self):
        with self.assertRaises(ValueError):r.check_path(self.root.parent/"outside",self.root)
    def test_missing_status_safe(self):
        v=self.runjob(self.req(op="workspace_status"))
        self.assertEqual(v["state"],"completed");self.assertEqual(v["result"]["sync"]["status"],"unavailable")
    def test_release_manifest_rejects_unknown(self):
        (self.root/"Logs").mkdir()
        (self.root/"Logs/gateway-desktop-final-candidate.json").write_text(json.dumps({"ok":True,"status":"built","hashes":{"../secret":"x"}}))
        v=self.runjob(self.req(op="release_integrity"))
        self.assertEqual(v["state"],"failed")
if __name__=="__main__":unittest.main(verbosity=2)
