import tempfile,unittest,uuid
from pathlib import Path
import managed_workspace as m
def ident():return uuid.uuid4().hex
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);self.d=m.Ledger(Path(td.name)/"jobs");self.i=ident();self.args={"workspace_id":ident()}
    def submit(self):return self.d.submit(self.i,"workspace_allocate",self.args)
    def test_durable_admission(self):
        a=self.submit();self.assertEqual(a["state"],"accepted");self.assertEqual(a["starts"],0)
        d=m.Ledger(self.d.base);self.assertTrue(d.submit(self.i,"workspace_allocate",self.args)["duplicate"])
        self.assertEqual(d.claim()["starts"],1);self.assertIsNone(d.claim())
    def test_id_conflict(self):
        self.submit()
        with self.assertRaises(ValueError):self.d.submit(self.i,"workspace_allocate",{"workspace_id":ident()})
    def test_wrong_schema(self):
        for op,args in (("shell",{}),("workspace_allocate",{"workspace_id":ident(),"command":"test"})):
            with self.assertRaises(ValueError):self.d.submit(self.i,op,args)
    def test_recover_receipt(self):
        self.submit();row=self.d.claim();self.d.publish(row,"completed",{"allocated":True})
        self.assertEqual(self.d.recover(),1);self.assertEqual(self.d.status(self.i)["state"],"completed")
        self.assertTrue(self.submit()["duplicate"]);self.assertIsNone(self.d.claim())
    def test_recover_unknown_never_replay(self):
        self.submit();self.d.claim();self.d.recover()
        self.assertEqual(self.d.status(self.i)["state"],"unknown");self.assertEqual(self.submit()["starts"],1);self.assertIsNone(self.d.claim())
    def test_corrupt_receipt(self):
        self.submit();row=self.d.claim();(self.d.receipts/(self.i+".json")).write_text('{"state":"completed"}')
        self.d.recover();self.assertEqual(self.d.status(self.i)["state"],"unknown")
    def test_cancel_before_start(self):
        self.submit();self.assertEqual(self.d.cancel(self.i)["state"],"cancelled");self.assertIsNone(self.d.claim())
    def test_cancel_running_does_not_interrupt(self):
        self.submit();self.d.claim();self.assertEqual(self.d.cancel(self.i)["state"],"running")
    def test_queue_limit(self):
        for _ in range(32):self.d.submit(ident(),"workspace_allocate",{"workspace_id":ident()})
        with self.assertRaises(ValueError):self.submit()
    def test_budget(self):
        with self.assertRaises(ValueError):self.d.submit(self.i,"artifact_put",{"sha256":"a"*64,"offset":0,"data_base64":"x"*100000})
if __name__=="__main__":unittest.main()
