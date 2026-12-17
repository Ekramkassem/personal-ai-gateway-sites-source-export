"""Tests use a disposable workspace, never actual project or scheduler."""
import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import maintenance as m
import local_tasks as j
import plan_engine as p
import plan_scheduler as s

class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r=Path(self.tmp.name)
        for n in ("Memory","Backups","Gateway","Logs"): (r/n).mkdir()
        self.root=r
        (r/"Gateway/gateway.py").write_text("fixture",encoding="utf-8")
        for mod,k,v in [(j,"ROOT",r),(j,"DB",r/"Memory/tasks.sqlite3"),
                         (j,"LOCK",r/"Memory/worker.lock"),(m,"ROOT",r),
                         (m,"TICK_LOCK",r/"Memory/maintenance.lock"),
                         (p,"DB",r/"Memory/plans.sqlite3"),(p.coord,"DB",r/"Memory/coordination.sqlite3"),(s,"LOCK",r/"Memory/plan-scheduler.lock"),
                         (p,"execute",lambda action:{"action":action}),
                         (j,"health",lambda:{"synthetic":True}),
                         (m.workflow,"resources",lambda:{"test_resources_ok":True,"disk_free_gib":10})]:
            patcher=patch.object(mod,k,v);patcher.start();self.addCleanup(patcher.stop)
    def test_daily_resume_and_dedup(self):
        a=m.tick("2026-01-01")
        self.assertTrue(a["daily_created"])
        self.assertEqual(j.status(a["daily_id"])["next_step"],1)
        self.assertFalse(m.tick("2026-01-01")["daily_created"])
        c=m.tick("2026-01-01")
        self.assertTrue(c["daily_verified"])
        self.assertTrue(m.tick("2026-01-01")["daily_verified"])
        self.assertEqual(len(j.recent()),1)
        self.assertEqual(len(list((self.root/"Backups").glob("*.zip"))),1)
    def test_interrupted_and_queued_job(self):
        i=j.submit("health")["id"]
        with j.db() as c:c.execute("UPDATE tasks SET state='running' WHERE id=?",(i,))
        m.tick("2026-01-01")
        m.tick("2026-01-01")
        self.assertEqual(j.status(i)["state"],"completed")
    def test_resource_deferral(self):
        with patch.object(m.workflow,"resources",return_value={"test_resources_ok":False}):
            self.assertEqual(m.tick("2026-01-01")["status"],"deferred")
        self.assertFalse(j.DB.exists())
    def test_tampered_backup(self):
        for _ in range(3): r=m.tick("2026-01-01")
        (self.root/"Backups"/("checkpoint-"+r["daily_id"]+".zip")).write_bytes(b"damaged")
        with self.assertRaisesRegex(RuntimeError,"digest mismatch"):m.tick("2026-01-01")
    def test_failure_not_automatically_retried(self):
        with patch.object(j,"health",side_effect=RuntimeError("fixture")):
            a=m.tick("2026-01-01")
        self.assertEqual(a["status"],"attention")
        self.assertEqual(m.tick("2026-01-01")["daily_state"],"failed")
    def test_only_scheduled_plan_resumes(self):
        steps=["resources","gateway_sources"]
        digest=p.preview(steps)["digest"]
        manual=p.create(steps,digest)["id"]
        automatic=p.create(steps,digest)["id"]
        s.schedule(automatic,digest)
        first=m.tick("2026-01-01")
        self.assertEqual(first["scheduled_plan"]["next_step"],1)
        self.assertEqual(p.status(manual)["next_step"],0)
        second=m.tick("2026-01-01")
        self.assertEqual(second["scheduled_plan"]["state"],"completed")
        self.assertEqual(p.status(manual)["next_step"],0)
    def test_exclusive_tick(self):
        with m.tick_lock():
            with self.assertRaisesRegex(RuntimeError,"already active"):m.tick("2026-01-01")
if __name__=="__main__":unittest.main(verbosity=2)
