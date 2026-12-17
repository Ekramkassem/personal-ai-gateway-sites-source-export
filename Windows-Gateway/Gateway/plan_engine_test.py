"""Regression tests for bounded composable workflows."""
import tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import plan_engine as p
import local_tasks as jobs
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        root=Path(td.name)
        for mod,k,v in [(p,"DB",root/"plans.sqlite3"),(p.coord,"DB",root/"coordination.sqlite3"),(jobs,"LOCK",root/"worker.lock"),(p,"execute",lambda s:{"action":s})]:
            x=patch.object(mod,k,v);x.start();self.addCleanup(x.stop)
    def make(self,steps):
        return p.create(steps,p.preview(steps)["digest"])["id"]
    def test_resume(self):
        i=self.make(["resources","maintenance_status","gateway_sources"])
        self.assertEqual(p.run(i,1)["next_step"],1)
        self.assertEqual(p.run(i,2)["state"],"completed")
        self.assertEqual(len(p.run(i,2)["results"]),3)
    def test_invalid(self):
        for steps in ([],["shell"],["resources"]*9):
            with self.assertRaises(ValueError):p.preview(steps)
        with self.assertRaises(ValueError):p.create(["resources"],"wrong")
    def test_interrupted(self):
        i=self.make(["resources"])
        with p.db() as c:c.execute("UPDATE plans SET state='running' WHERE id=?",(i,))
        self.assertEqual(p.run(i)["state"],"completed")
    def test_fail_retry(self):
        i=self.make(["resources"])
        with patch.object(p,"execute",side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):p.run(i)
        self.assertEqual(p.status(i)["state"],"failed")
        with self.assertRaises(RuntimeError):p.run(i)
        self.assertEqual(p.retry(i)["state"],"queued")
        self.assertEqual(p.run(i)["state"],"completed")
    def test_cancel(self):
        i=self.make(["resources"])
        self.assertEqual(p.cancel(i)["state"],"cancelled")
        self.assertEqual(p.run(i)["next_step"],0)
    def test_tamper(self):
        i=self.make(["resources"])
        with p.db() as c:c.execute("UPDATE plans SET steps=? WHERE id=?",('["gateway_sources"]',i))
        with self.assertRaises(RuntimeError):p.status(i)
    def test_snapshot_conflict_keeps_checkpoint(self):
        i=self.make(["resources","gateway_sources"])
        held=p.coord.claim("writer",["gateway-write"],db=p.coord.DB)
        with self.assertRaises(p.coord.ResourceBusy):p.run(i,2)
        state=p.status(i)
        self.assertEqual((state["state"],state["next_step"],len(state["results"])),("queued",1,1))
        p.coord.finish(held["reservation_id"],db=p.coord.DB)
        self.assertEqual(p.run(i)["state"],"completed")
        self.assertEqual(p.coord.status(db=p.coord.DB),[])
    def test_overlap(self):
        i=self.make(["resources"])
        with jobs.worker_lock():
            with self.assertRaises(RuntimeError):p.run(i)
if __name__=="__main__":unittest.main(verbosity=2)
