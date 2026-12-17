"""Exercise actual cross-process reservation conflicts using a disposable database."""
import json,sys,subprocess,tempfile,unittest
from pathlib import Path
import coordination as c

def child():
    db=Path(sys.argv[2])
    print(json.dumps(c.claim(sys.argv[3],sys.argv[4:],db=db)))

class Tests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.db=Path(t.name)/"locks.sqlite3"
    def claim(self,who,*resources):
        return c.claim(who,list(resources),db=self.db)
    def test_independent_projects(self):
        a=self.claim("chat-a","gateway-write")
        b=self.claim("chat-b","brain-write")
        self.assertTrue(a["acquired"] and b["acquired"])
    def test_atomic_conflict(self):
        self.claim("chat-a","desktop")
        self.assertFalse(self.claim("chat-b","desktop","brain-write")["acquired"])
        self.assertEqual([r["resource"] for r in c.status(self.db)],["desktop"])
    def test_release_and_renew(self):
        a=self.claim("chat-a","desktop","heavy-work")
        token=a["reservation_id"]
        self.assertTrue(c.finish(token,True,db=self.db)["renewed"])
        self.assertTrue(c.finish(token,db=self.db)["released"])
        self.assertTrue(self.claim("chat-b","desktop")["acquired"])
    def test_invalid_id_and_resource(self):
        with self.assertRaises(ValueError):c.finish("0"*32,db=self.db)
        with self.assertRaises(ValueError):self.claim("chat-a","../unknown")
        with self.assertRaises(ValueError):self.claim("chat-a","desktop","desktop")
    def test_stale_never_stolen(self):
        self.claim("chat-a","gateway-write")
        with c.transaction(self.db) as conn:conn.execute("UPDATE reservations SET updated=0")
        self.assertTrue(c.status(self.db)[0]["review_stale"])
        self.assertFalse(self.claim("chat-b","gateway-write")["acquired"])
    def test_real_parallel_processes(self):
        args=[sys.executable,str(Path(__file__).resolve()),"--child",str(self.db)]
        p1=subprocess.Popen(args+["chat-a","desktop"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
        p2=subprocess.Popen(args+["chat-b","desktop"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
        r=[]
        for p in (p1,p2):
            out,err=p.communicate(timeout=15)
            self.assertEqual(p.returncode,0,err)
            r.append(json.loads(out))
        self.assertEqual(sum(x["acquired"] for x in r),1)
        self.assertEqual(len(c.status(self.db)),1)
    def test_reserved_releases_after_exception(self):
        with self.assertRaisesRegex(RuntimeError,"fixture failure"):
            with c.reserved(["desktop","heavy-work"],"test",db=self.db):
                self.assertEqual(len(c.status(self.db)),1)
                raise RuntimeError("fixture failure")
        self.assertEqual(c.status(self.db),[])
    def test_reserved_conflict_never_enters(self):
        held=self.claim("other","desktop")
        with self.assertRaises(c.ResourceBusy):
            with c.reserved(["desktop","heavy-work"],"test",db=self.db):
                self.fail("Conflicting work entered")
        self.assertEqual([r["resource"] for r in c.status(self.db)],["desktop"])
        c.finish(held["reservation_id"],db=self.db)
    def test_desktop_resource_floor_prevents_subprocess_and_releases(self):
        import asyncio
        from unittest.mock import patch
        from functools import partial
        import gateway_v7 as g
        sample={"ram_available_gib":0.9,"disk_free_gib":10,"test_resources_ok":False}
        original=c.reserved
        with patch.object(g.w,"resources",return_value=sample), patch.object(g.coord,"reserved",partial(original,db=self.db)), patch.object(g.jobs,"worker_lock",g.nullcontext), patch.object(g.subprocess,"run") as dispatch:
            result=asyncio.run(g.desktop_helper(smoke=True))
            self.assertEqual(result["error"],"resource_floor")
            self.assertEqual(result["resources"]["ram_available_gib"],0.9)
            dispatch.assert_not_called()
        self.assertEqual(c.status(self.db),[])
    def test_status_hides_reservation_id(self):
        a=self.claim("chat-a","desktop")
        self.assertNotIn(a["reservation_id"],json.dumps(c.status(self.db)))
if __name__=="__main__":
    if sys.argv[1:2]==["--child"]:child()
    else:
        import io
        buf=io.StringIO()
        result=unittest.TextTestRunner(stream=buf,verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests))
        report={"passed":result.wasSuccessful(),"tests":result.testsRun,"details":buf.getvalue()}
        root=Path(__file__).resolve().parent.parent
        path=root/"Logs"/"coordination-test.json"
        if result.wasSuccessful():
            report["live_reservations"]=c.status()
            try:
                proc=subprocess.run([sys.executable,str(Path(__file__).with_name("gateway_v8.py")),"--self-test"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=110,creationflags=subprocess.CREATE_NO_WINDOW)
                report["integration"]=json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1]) if proc.returncode==0 else {"passed":False,"exit":proc.returncode,"error_tail":proc.stderr.decode("utf-8",errors="replace")[-2000:]}
            except Exception as exc:
                report["integration"]={"passed":False,"error":type(exc).__name__}
            report["passed"]=report["integration"].get("passed",False)
        report["queue_regression"]={}
        for filename in ("plan_engine_test.py","plan_scheduler_test.py","maintenance_test.py","window_sequence_test.py","model_router_test.py","agent_loop_test.py","dispatch_journal_test.py"):
            try:
                proc=subprocess.run([sys.executable,str(Path(__file__).with_name(filename))],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30,creationflags=subprocess.CREATE_NO_WINDOW)
                report["queue_regression"][filename]={"exit":proc.returncode,"details":proc.stderr.decode("utf-8",errors="replace")[-5000:]}
            except Exception as exc:
                report["queue_regression"][filename]={"exit":1,"error":type(exc).__name__}
        try:
            import workflow
            proc=subprocess.run([str(workflow.NODE),"--test",str(Path(__file__).with_name("browser_session_test.cjs"))],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=20,env=workflow.env(),creationflags=subprocess.CREATE_NO_WINDOW)
            report["queue_regression"]["browser_session_test.cjs"]={"exit":proc.returncode,"details":proc.stdout.decode("utf-8",errors="replace")[-5000:]}
        except Exception as exc:
            report["queue_regression"]["browser_session_test.cjs"]={"exit":1,"error":type(exc).__name__}
        try:
            import os
            python=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/python/Scripts/python.exe"
            proc=subprocess.run([str(python),str(Path(__file__).with_name("browser_process_guard.py")),"--self-test"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20,env=workflow.env(),creationflags=subprocess.CREATE_NO_WINDOW)
            guard=json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
            report["process_guard"]=guard
            report["passed"]=report["passed"] and proc.returncode==0 and guard.get("ok") is True and guard.get("remaining_processes")==0
        except Exception as exc:
            report["process_guard"]={"ok":False,"error":type(exc).__name__}
            report["passed"]=False
        report["passed"]=report["passed"] and all(x["exit"]==0 for x in report["queue_regression"].values())
        try:
            proc=subprocess.run([sys.executable,str(Path(__file__).with_name("gateway_v9.py")),"--self-test"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=45,creationflags=subprocess.CREATE_NO_WINDOW)
            report["agent_cycle_integration"]=json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1]) if proc.returncode==0 else {"passed":False,"exit":proc.returncode,"error_tail":proc.stderr.decode("utf-8",errors="replace")[-4000:]}
        except Exception as exc:
            report["agent_cycle_integration"]={"passed":False,"error":type(exc).__name__}
        report["passed"]=report["passed"] and report["agent_cycle_integration"].get("passed") is True
        try:
            proc=subprocess.run([sys.executable,str(Path(__file__).with_name("gateway_v10.py")),"--self-test"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=45,creationflags=subprocess.CREATE_NO_WINDOW)
            report["dispatch_integration"]=json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1]) if proc.returncode==0 else {"passed":False,"exit":proc.returncode,"error_tail":proc.stderr.decode("utf-8",errors="replace")[-4000:]}
        except Exception as exc:
            report["dispatch_integration"]={"passed":False,"error":type(exc).__name__}
        report["passed"]=report["passed"] and report["dispatch_integration"].get("passed") is True
        path.write_text(json.dumps(report),encoding="utf-8")
        raise SystemExit(0 if report["passed"] else 1)
