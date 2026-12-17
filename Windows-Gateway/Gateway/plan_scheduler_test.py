"""Tests for explicit automatic plan scheduling; isolated databases."""
import tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import plan_engine as p
import plan_scheduler as s
import local_tasks as jobs
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);root=Path(td.name)
        for mod,key,val in [(p,"DB",root/"plans.sqlite3"),(p.coord,"DB",root/"coordination.sqlite3"),(s,"LOCK",root/"scheduler.lock"),(jobs,"LOCK",root/"worker.lock"),(p,"execute",lambda x:{"action":x})]:
            q=patch.object(mod,key,val);q.start();self.addCleanup(q.stop)
    def plan(self):
        steps=["resources","gateway_sources"]
        return p.create(steps,p.preview(steps)["digest"])
    def test_optin_and_resume(self):
        a=self.plan();i=a["id"]
        self.assertEqual(s.run_next()["state"],"idle")
        s.schedule(i,a["digest"]);s.schedule(i,a["digest"])
        self.assertEqual(s.run_next()["next_step"],1)
        self.assertEqual(s.run_next()["state"],"completed")
        self.assertEqual(s.run_next()["state"],"idle")
        self.assertEqual(len(p.status(i)["results"]),2)
    def test_invalid_digest(self):
        a=self.plan()
        with self.assertRaises(ValueError):s.schedule(a["id"],"wrong")
        self.assertEqual(s.run_next()["state"],"idle")
    def test_unschedule(self):
        a=self.plan();i=a["id"];s.schedule(i,a["digest"])
        s.unschedule(i)
        self.assertEqual(s.run_next()["state"],"idle")
        self.assertEqual(p.status(i)["next_step"],0)
    def test_busy_does_not_retry_or_fail(self):
        a=self.plan();i=a["id"];s.schedule(i,a["digest"])
        with jobs.worker_lock():self.assertEqual(s.run_next()["state"],"deferred")
        self.assertEqual(p.status(i)["state"],"queued")
    def test_failed_requires_review(self):
        a=self.plan();i=a["id"];s.schedule(i,a["digest"])
        with patch.object(p,"execute",side_effect=ValueError("test")):
            self.assertEqual(s.run_next()["state"],"failed")
        self.assertEqual(s.run_next()["state"],"idle")
        self.assertEqual(p.status(i)["state"],"failed")
    def test_cancelled_plan_not_run(self):
        a=self.plan();i=a["id"];s.schedule(i,a["digest"]);p.cancel(i)
        self.assertEqual(s.run_next()["state"],"idle")
    def test_skip_blocked_then_resume(self):
        a=p.create(["project_snapshot"],p.preview(["project_snapshot"])["digest"])
        b=p.create(["resources"],p.preview(["resources"])["digest"])
        s.schedule(a["id"],a["digest"]);s.schedule(b["id"],b["digest"])
        held=p.coord.claim("writer",["brain-write"],db=p.coord.DB)
        q=s.queue_status()
        self.assertEqual(q["entries"][0]["plan_id"],a["id"])
        self.assertEqual(q["entries"][0]["conflicts"][0]["resource"],"brain-write")
        r=s.run_next()
        self.assertEqual((r["plan_id"],r["state"],r["skipped"]),(b["id"],"completed",1))
        self.assertEqual(s.run_next()["reason"],"resource_busy")
        self.assertEqual(p.status(a["id"])["next_step"],0)
        p.coord.finish(held["reservation_id"],db=p.coord.DB)
        self.assertEqual(s.run_next()["state"],"completed")
        self.assertEqual(s.queue_status()["entries"],[])
    def test_tampered_approval_rejected(self):
        a=self.plan();i=a["id"];s.schedule(i,a["digest"])
        with p.db() as c:c.execute("UPDATE scheduled_plans SET approved_digest='wrong' WHERE plan_id=?",(i,))
        with self.assertRaises(RuntimeError):s.run_next()
        self.assertEqual(p.status(i)["next_step"],0)
if __name__=="__main__":unittest.main(verbosity=2)
