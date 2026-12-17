"""Deterministic workflow policy tests; no subprocesses and no project edits."""
import tempfile
import unittest
import json
import threading
from pathlib import Path
from unittest.mock import patch
import workflow as w

GOOD={"head":w.REVIEWED_HEAD,"tracked_clean":True,"tracked_changes":0,"untracked_count":0}
def tap(n, failures=0, skipped=0):
    return f"# tests {n}\n# pass {n-failures-skipped}\n# fail {failures}\n# skipped {skipped}\n# cancelled 0\n# todo 0\n"

class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name,value in [("DB",Path(self.tmp.name)/"test.sqlite3"),("resources",lambda:{"test_resources_ok":True}),("snapshot",lambda:dict(GOOD))]:
            p=patch.object(w,name,value); p.start(); self.addCleanup(p.stop)
    def test_exact_count(self):
        with patch.object(w,"invoke",return_value=(0,tap(3))):
            self.assertTrue(w.run_profile("cvd")["passed"])
        with patch.object(w,"invoke",return_value=(0,tap(1))):
            self.assertFalse(w.run_profile("cvd")["passed"])
        with patch.object(w,"invoke",return_value=(0,tap(3,skipped=1))):
            self.assertFalse(w.run_profile("cvd")["passed"])
    def test_baseline_changed(self):
        with patch.object(w,"snapshot",return_value={**GOOD,"head":"0"*40}),patch.object(w,"invoke") as invoke:
            with self.assertRaisesRegex(RuntimeError,"HEAD differs"):
                w.run_profile("cvd")
            invoke.assert_not_called()
    def test_active_row_rejects_overlap(self):
        entered=threading.Event(); release=threading.Event(); result=[]
        def fake_invoke(*a,**k):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
            return 0,tap(3)
        with patch.object(w,"invoke",side_effect=fake_invoke):
            t=threading.Thread(target=lambda:result.append(w.run_profile("cvd")))
            t.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(RuntimeError,"active or interrupted"):
                    w.run_profile("router_mock")
            finally:
                release.set(); t.join(8)
            self.assertFalse(t.is_alive())
            self.assertTrue(result[0]["passed"])
    def test_history_does_not_drop_other_profile(self):
        with w.db() as c:
            c.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",("old","2025-01-01",None,"router_mock",w.REVIEWED_HEAD,"failed",json.dumps({"passed":False})))
            for i in range(35):
                c.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",(f"new{i}",f"2026-01-01T00:00:{i:02}",None,"cvd",w.REVIEWED_HEAD,"failed",None))
        latest,active=w.latest_runs()
        self.assertEqual(latest["router_mock"]["id"],"old")
        self.assertEqual(latest["cvd"]["id"],"new34")
        self.assertFalse(active)
    def test_reject_unknown_profile(self):
        with patch.object(w,"invoke") as invoke:
            with self.assertRaises(ValueError): w.run_profile("unknown")
            invoke.assert_not_called()
if __name__=="__main__":
    unittest.main(verbosity=2)
