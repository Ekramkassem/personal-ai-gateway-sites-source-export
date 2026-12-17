"""Policy and persistence tests using an isolated temporary workspace."""
import unittest,tempfile,sqlite3,json,zipfile
from pathlib import Path
from unittest.mock import patch
import local_tasks as j

class LocalTasksTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        for n in ("Memory","Backups","Gateway"): (root/n).mkdir()
        (root/"Gateway"/"gateway.py").write_text("fixture",encoding="utf-8")
        for k,v in [("ROOT",root),("DB",root/"Memory/tasks.sqlite3"),("LOCK",root/"Memory/task-worker.lock"),
                    ("health",lambda:{"synthetic":True})]:
            p=patch.object(j,k,v); p.start();self.addCleanup(p.stop)
    def test_durable_step_resume(self):
        i=j.submit("health")["id"]
        self.assertEqual(j.run(i)["next_step"],1)
        self.assertEqual(j.status(i)["state"],"queued")
        self.assertEqual(j.run(i)["state"],"completed")
        self.assertEqual(j.run(i)["next_step"],2)
    def test_interrupted_idempotent_step(self):
        i=j.submit("health")["id"]
        with j.db() as c: c.execute("UPDATE tasks SET state='running' WHERE id=?",(i,))
        self.assertEqual(j.run(i,2)["state"],"completed")
    def test_reject_and_cancel(self):
        with self.assertRaises(ValueError):j.submit("arbitrary command")
        i=j.submit("health")["id"]
        self.assertEqual(j.cancel(i)["state"],"cancelled")
        self.assertEqual(j.run(i)["next_step"],0)
    def test_failure_retry(self):
        i=j.submit("health")["id"]
        with patch.object(j,"health",side_effect=RuntimeError("fixture")):
            with self.assertRaises(RuntimeError): j.run(i)
        self.assertEqual(j.status(i)["state"],"failed")
        self.assertEqual(j.retry(i)["state"],"queued")
        self.assertEqual(j.run(i,2)["state"],"completed")
    def test_memory_search(self):
        n=j.note("Demo","local gateway checkpoint")
        self.assertEqual(j.search("gateway checkpoint")[0]["id"],n)
        self.assertEqual(j.search("nonexistent"),[])
    def test_backup_integrity(self):
        i=j.submit("checkpoint")["id"]
        with patch.object(j.w,"resources",return_value={"disk_free_gib":10}):
            result=j.run(i,3)
            self.assertEqual(result["state"],"completed")
            b=result["results"][-1]["result"]
            self.assertTrue(b["verified"])
            self.assertEqual(j.make_backup(i)["sha256"],b["sha256"])
        with zipfile.ZipFile(j.ROOT/"Backups"/b["file"]) as z:
            self.assertIsNone(z.testzip())
            with tempfile.TemporaryDirectory() as td:
                p=Path(td)/"restored.sqlite3"
                p.write_bytes(z.read("Memory/tasks.sqlite3"))
                c=sqlite3.connect(p)
                try: self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0],"ok")
                finally: c.close()
    def test_parallel(self):
        self.assertEqual(j.parallel_probe()["workers"],2)
    def test_exclusive_worker(self):
        with j.worker_lock():
            with self.assertRaises(RuntimeError):
                with j.worker_lock(): pass
if __name__=="__main__":unittest.main(verbosity=2)
