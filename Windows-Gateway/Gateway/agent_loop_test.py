"""Durable-cycle regressions using disposable SQLite stores."""
import unittest,tempfile,uuid
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
import agent_loop as a
import plan_engine as p
import plan_scheduler as s
import local_tasks as jobs

class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);root=Path(td.name)
        self.actions=[]
        def perform(step):
            self.actions.append(step)
            return {"resources":{"ram_available_gib":3,"disk_free_gib":10,"test_resources_ok":True},"maintenance_status":{"date":datetime.now().date().isoformat(),"status":"ok","daily_state":"completed","daily_verified":True},"gateway_sources":{k:"a"*64 for k in jobs.SOURCES},"project_snapshot":{"head":"b"*40,"tracked_clean":True,"tracked_changes":0,"untracked_count":0}}[step]
        for mod,k,v in [(p,"DB",root/"plans.sqlite3"),(p.coord,"DB",root/"coord.sqlite3"),(jobs,"LOCK",root/"worker.lock"),(s,"LOCK",root/"scheduler.lock"),(p,"execute",perform)]:
            x=patch.object(mod,k,v);x.start();self.addCleanup(x.stop)
    def make(self,goal="runtime_health",rid=None,schedule=False):
        return a.start(goal,a.preview(goal)["digest"],rid or uuid.uuid4().hex,schedule)
    def test_review_and_idempotent_completion(self):
        i=self.make()["plan_id"]
        self.assertEqual(a.tick(i,1)["next_step"],1)
        r=a.tick(i,2)
        self.assertEqual((r["state"],r["review"]["outcome"]),("completed","passed"))
        self.assertEqual(a.tick(i,4),r)
        self.assertEqual(self.actions,["resources","maintenance_status"])
    def test_lost_start_reply(self):
        rid=uuid.uuid4().hex
        first=self.make(rid=rid);a.tick(first["plan_id"],1)
        second=self.make(rid=rid)
        self.assertEqual(first["plan_id"],second["plan_id"])
        self.assertEqual(second["next_step"],1)
        with self.assertRaises(ValueError):self.make("gateway_health",rid)
    def test_interrupted_running_step_replays_only_uncommitted(self):
        i=self.make()["plan_id"];a.tick(i,1)
        with p.db() as c:c.execute("UPDATE plans SET state='running' WHERE id=?",(i,))
        self.assertEqual(a.tick(i)["review"]["outcome"],"passed")
        self.assertEqual(self.actions,["resources","maintenance_status"])
    def test_resource_conflict_resumes(self):
        i=self.make("gateway_health")["plan_id"]
        hold=p.coord.claim("other",["gateway-write"],db=p.coord.DB)
        r=a.tick(i,4)
        self.assertEqual((r["next_step"],r["deferred"]),(1,"resource_busy"))
        p.coord.finish(hold["reservation_id"],db=p.coord.DB)
        self.assertEqual(a.tick(i,4)["review"]["outcome"],"passed")
        self.assertEqual(self.actions.count("resources"),1)
    def test_needs_review_is_not_pass(self):
        i=self.make()["plan_id"]
        with patch.object(p,"execute",return_value={}):r=a.tick(i,4)
        self.assertEqual(r["state"],"completed")
        self.assertEqual(r["review"]["outcome"],"needs_review")
        self.assertFalse(r["review"]["automatic_repair"])
    def test_scheduler_opt_in(self):
        self.assertEqual(s.run_next()["state"],"idle")
        i=self.make(schedule=True)["plan_id"]
        for _ in range(3):s.run_next()
        self.assertEqual(a.state(i)["review"]["outcome"],"passed")
        self.assertEqual(s.run_next()["state"],"idle")
    def test_failed_no_auto_retry(self):
        i=self.make()["plan_id"]
        with patch.object(p,"execute",side_effect=RuntimeError("fixture")):r=a.tick(i)
        self.assertEqual(r["state"],"failed")
        self.assertEqual(a.tick(i)["next_step"],0)
        self.assertEqual(self.actions,[])
    def test_invalid_approval_and_scope(self):
        with self.assertRaises(ValueError):a.start("runtime_health","bad",uuid.uuid4().hex)
        with self.assertRaises(ValueError):a.preview("run_shell")
        with self.assertRaises(ValueError):a.start("runtime_health",a.preview("runtime_health")["digest"],None)
        with self.assertRaises(ValueError):p.preview(["review_receipts","resources"])
        with self.assertRaises(ValueError):p.preview(["resources","resources","review_receipts"])
    def test_corrupt_checkpoint_refused(self):
        i=self.make()["plan_id"]
        with p.db() as c:c.execute("UPDATE plans SET next_step=1 WHERE id=?",(i,))
        with self.assertRaises(RuntimeError):a.tick(i)
        self.assertEqual(self.actions,[])
    def test_non_cycle_rejected(self):
        i=p.create(["resources"],p.preview(["resources"])["digest"])["id"]
        with self.assertRaises(ValueError):a.tick(i)
    def test_cancel_no_replay(self):
        i=self.make()["plan_id"];p.cancel(i)
        self.assertEqual(a.tick(i)["state"],"cancelled")
        self.assertEqual(self.actions,[])
    def test_stale_maintenance_dirty_project_and_incomplete_hashes(self):
        for action,value in [("maintenance_status",{"date":"2000-01-01","status":"ok","daily_state":"completed","daily_verified":True}),("project_snapshot",{"head":"b"*40,"tracked_clean":True,"tracked_changes":0,"untracked_count":1}),("gateway_sources",{})]:
            self.assertEqual(p.review_receipts([{"step":action,"value":value}])["outcome"],"needs_review")
if __name__=="__main__":unittest.main(verbosity=2)
