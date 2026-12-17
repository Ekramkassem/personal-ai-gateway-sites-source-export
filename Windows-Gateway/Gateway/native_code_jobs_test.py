"""No provider calls. Durable job lifecycle and exact evidence tests."""
import hashlib,json,tempfile,unittest,uuid
from pathlib import Path
import native_code_jobs as j
import code_collaboration as c
T="01a270bd-9d7c-7ed2-a148-9db703b929bb"
V="01a270bd-a22e-7500-b381-3790f943df56"
def sha(b):return hashlib.sha256(b).hexdigest()
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);self.root=Path(td.name)
        self.store=c.Collaboration(self.root/"store");self.w=uuid.uuid4().hex;self.store.allocate(self.w)
        self.src=b"def f(x):\n    return x\n";self.h=sha(self.src)
        self.store.put(self.h,0,self.src);self.store.seal(self.h,len(self.src));self.store.apply(self.w,"a.py",None,self.h)
        self.jobs=j.Jobs(self.root/"jobs",self.store);self.i=uuid.uuid4().hex
    def prepare(self,task="Return twice x"):return self.jobs.prepare(self.i,self.w,"a.py",self.h,task)
    def evidence(self,answer=None,prompt=None,status="completed"):
        v=self.jobs.get(self.i)
        if answer is None:answer=json.dumps({"path":"a.py","base_sha256":self.h,"source":"def f(x):\n    return x * 2\n"})
        return {"id":T,"cwd":str(self.store.work/self.w/"files"),"status":{"type":"idle"},"turns":[{"id":V,"status":status,"items":[{"type":"userMessage","content":[{"type":"text","text":v["prompt"] if prompt is None else prompt}]},{"type":"agentMessage","text":answer}]}]}
    def admit(self):
        self.prepare();self.assertTrue(self.jobs._claim(self.i,T))
    def ready(self):
        self.admit();self.assertTrue(self.jobs._record(self.i,self.evidence()));return self.jobs.status(self.i)["artifact"]
    def test_prepare_and_dedup(self):
        self.assertEqual(self.prepare()["state"],"prepared")
        self.assertTrue(self.prepare()["duplicate"])
        with self.assertRaises(ValueError):self.prepare("different")
    def test_stale_source(self):
        self.store.target(self.w,"a.py").write_bytes(b"# changed")
        with self.assertRaises(ValueError):self.prepare()
    def test_one_claim(self):
        self.admit();self.assertFalse(self.jobs._claim(self.i,T))
        new=j.Jobs(self.root/"jobs",self.store)
        self.assertEqual(new.status(self.i)["state"],"sending")
        self.assertFalse(new._claim(self.i,T))
    def test_recover_without_ack(self):
        self.admit();self.jobs._move(self.i,"sending","uncertain")
        self.assertTrue(self.jobs._record(self.i,self.evidence()))
        self.assertEqual(self.jobs.status(self.i)["turn"],V)
    def test_wrong_prompt(self):
        self.admit();self.assertFalse(self.jobs._record(self.i,self.evidence(prompt="other")))
    def test_duplicate_provider_turn(self):
        self.admit();v=self.evidence();v["turns"].append(v["turns"][0])
        self.assertFalse(self.jobs._record(self.i,v))
    def test_wrong_path_rejected(self):
        self.admit();v=self.evidence(answer=json.dumps({"path":"b.py","base_sha256":self.h,"source":"pass"}))
        self.assertTrue(self.jobs._record(self.i,v));self.assertEqual(self.jobs.status(self.i)["state"],"rejected")
    def test_interrupted_no_apply(self):
        self.admit();self.assertTrue(self.jobs._record(self.i,self.evidence(status="interrupted")))
        self.assertEqual(self.jobs.status(self.i)["state"],"interrupted")
        with self.assertRaises(ValueError):self.jobs.apply(self.i,self.h)
    def test_ready_not_applied(self):
        h=self.ready();self.assertEqual(self.store.target(self.w,"a.py").read_bytes(),self.src)
        self.assertNotEqual(h,self.h);self.assertEqual(self.jobs.status(self.i)["state"],"ready")
    def test_collect_returns_verified_sealed_source(self):
        h=self.ready();result=self.jobs.collect(self.i)
        self.assertTrue(result["artifact_verified"]);self.assertTrue(result["artifact_source_included"])
        self.assertEqual(result["artifact_sha256"],h)
        self.assertEqual(result["artifact_source"],"def f(x):\n    return x * 2\n")
        self.assertEqual(sha(result["artifact_source"].encode()),h)
    def test_collect_fails_closed_on_corrupt_artifact(self):
        h=self.ready();self.store.blob(h).write_bytes(b"corrupt")
        with self.assertRaises(ValueError):self.jobs.collect(self.i)
    def test_collect_does_not_expose_unfinished_job(self):
        self.prepare();result=self.jobs.collect(self.i)
        self.assertFalse(result["result_available"]);self.assertNotIn("artifact_source",result)
    def test_explicit_apply(self):
        h=self.ready();self.assertEqual(self.jobs.apply(self.i,h)["state"],"applied")
        self.assertEqual(self.jobs.apply(self.i,h)["state"],"already_present")
        self.assertEqual(self.store.snapshot(self.w,"a.py")["sha256"],h)
    def test_conflict(self):
        h=self.ready();self.store.target(self.w,"a.py").write_bytes(b"# another coder")
        self.assertEqual(self.jobs.apply(self.i,h)["state"],"conflict")
        self.assertEqual(self.store.target(self.w,"a.py").read_bytes(),b"# another coder")
    def test_wrong_artifact(self):
        self.ready()
        with self.assertRaises(ValueError):self.jobs.apply(self.i,self.h)
    def test_applied_not_replayed(self):
        h=self.ready();self.jobs.apply(self.i,h)
        self.store.target(self.w,"a.py").write_bytes(self.src)
        self.assertEqual(self.jobs.apply(self.i,h)["state"],"conflict")
        self.assertEqual(self.store.target(self.w,"a.py").read_bytes(),self.src)
if __name__=="__main__":unittest.main(verbosity=2)
