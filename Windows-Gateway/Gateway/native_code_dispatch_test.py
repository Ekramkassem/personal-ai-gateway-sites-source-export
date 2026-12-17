"""No inference. Admission, crash recovery and one-shot dispatch regression tests."""
import tempfile,unittest,uuid
from pathlib import Path
import native_code_dispatch as d
def ident():return uuid.uuid4().hex
class Fake:
    def __init__(self):self.rows={};self.calls=[];self.out=None
    def status(self,i):return self.rows.get(i)
    def collect(self,i):
        row=self.rows.get(i)
        if not row:return None
        if row.get("state") not in ("ready","applied") or not row.get("artifact"):
            return {**row,"result_available":False,"artifact_verified":False}
        return {**row,"result_available":True,"artifact_verified":True,"artifact_source":"def review(): return 'delivered'","artifact_source_included":True}
    def run(self,i):
        self.calls.append(("run",i))
        if isinstance(self.out,BaseException):raise self.out
        result=self.out or {"id":i,"state":"ready","artifact":"a"*64,"prompt":"not in receipt"}
        self.rows[i]={"id":i,"state":result.get("state","ready"),"artifact":result.get("artifact"),
                      "thread":result.get("thread"),"turn":result.get("turn"),"error":result.get("error"),
                      "owned_job_clean":result.get("owned_job_clean",True)}
        return result
    def reconcile(self,i):
        self.calls.append(("reconcile",i))
        result={"id":i,"state":"ready","artifact":"a"*64}
        self.rows[i]={"id":i,"state":"ready","artifact":"a"*64,"thread":"thread","turn":"turn","owned_job_clean":True}
        return result
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.f=Fake();self.job=ident();self.f.rows[self.job]={"state":"prepared"}
        self.d=d.Dispatch(Path(td.name)/"dispatch",self.f);self.i=ident()
    def submit(self):return self.d.submit(self.i,self.job,"run")
    def test_ack_before_run(self):
        a=self.submit();self.assertEqual(a["state"],"accepted");self.assertEqual(a["starts"],0);self.assertEqual(self.f.calls,[])
        b=self.d.once();self.assertEqual(b["state"],"completed");self.assertEqual(b["starts"],1);self.assertNotIn("prompt",b["result"])
        self.assertTrue(b["job_result"]["artifact_verified"])
        self.assertIn("delivered",b["job_result"]["artifact_source"])
    def test_lost_ack_duplicate(self):
        self.submit();self.assertTrue(self.submit()["duplicate"]);self.d.once();self.assertEqual(self.submit()["state"],"completed");self.assertEqual(self.d.once()["state"],"idle");self.assertEqual(len(self.f.calls),1)
    def test_conflicting_identity(self):
        self.submit()
        with self.assertRaises(ValueError):self.d.submit(self.i,self.job,"reconcile")
    def test_second_dispatch_blocked(self):
        self.submit()
        with self.assertRaises(ValueError):self.d.submit(ident(),self.job,"run")
    def test_crash_unknown(self):
        self.submit();self.f.out=KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):self.d.once()
        # A status read recovers the stale running row to unknown; it never replays.
        self.assertEqual(self.d.status(self.i)["state"],"unknown")
        self.assertEqual(self.d.once()["state"],"idle");self.assertEqual(self.d.status(self.i)["state"],"unknown")
        with self.assertRaises(ValueError):self.d.submit(ident(),self.job,"run")
        self.assertEqual(len(self.f.calls),1)
    def test_recover_completed_from_sealed_job_result(self):
        self.submit()
        self.f.rows[self.job]={"id":self.job,"state":"ready","artifact":"a"*64,"thread":"thread","turn":"turn"}
        with self.d.connect() as db:
            db.execute("UPDATE dispatch SET state='running',starts=1 WHERE id=?",(self.i,))
        status=self.d.status(self.i)
        self.assertEqual(status["state"],"completed")
        self.assertTrue(status["job_result"]["artifact_verified"])
        self.assertTrue(status["result"]["recovered_from_sealed_result"])
        self.assertEqual(self.f.calls,[])
    def test_deferred_explicit_retry(self):
        self.submit();self.f.out={"state":"prepared","deferred":"memory"}
        self.assertEqual(self.d.once()["state"],"deferred");self.assertEqual(self.d.once()["state"],"idle")
        self.f.out=None;j=ident();self.d.submit(j,self.job,"run");self.assertEqual(self.d.once()["id"],j)
    def test_uncertain_reconcile_not_replay(self):
        self.submit();self.f.out={"state":"uncertain"};self.assertEqual(self.d.once()["state"],"unknown")
        self.f.rows[self.job]["state"]="uncertain"
        self.d.submit(ident(),self.job,"reconcile");self.assertEqual(self.d.once()["state"],"completed")
        self.assertEqual([x[0] for x in self.f.calls],["run","reconcile"])
    def test_cleanup_uncertain(self):
        self.submit();self.f.out={"state":"ready","artifact":"a"*64,"owned_job_clean":False}
        result=self.d.once()
        self.assertEqual(result["state"],"unknown")
        self.assertTrue(result["job_result"]["artifact_verified"])
    def test_bad_state(self):
        self.submit();self.f.out={"state":"unexpected"};self.assertEqual(self.d.once()["state"],"unknown")
    def test_fifo_one_at_a_time(self):
        self.submit();job=ident();self.f.rows[job]={"state":"prepared"};second=ident();self.d.submit(second,job,"run")
        self.assertEqual(self.d.once()["id"],self.i);self.assertEqual(self.d.status(second)["state"],"accepted");self.assertEqual(self.d.once()["id"],second)
    def test_cancel_before_start(self):
        self.submit();self.assertEqual(self.d.cancel(self.i)["state"],"cancelled");self.assertEqual(self.d.once()["state"],"idle");self.assertEqual(self.f.calls,[]);self.assertTrue(self.submit()["duplicate"])
    def test_cancel_after_completion_unchanged(self):
        self.submit();self.d.once();self.assertEqual(self.d.cancel(self.i)["state"],"completed");self.assertEqual(len(self.f.calls),1)
    def test_invalid_operation(self):
        with self.assertRaises(ValueError):self.d.submit(self.i,self.job,"shell")
if __name__=="__main__":unittest.main(verbosity=2)
