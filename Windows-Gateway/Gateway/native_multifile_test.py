import tempfile,uuid,unittest,json,hashlib
from pathlib import Path
import native_multifile as m
import parallel_workspace as w
import code_collaboration as c
T="01a270bd-9d7c-7ed2-a148-9db703b929bb";V="01a270bd-a22e-7500-b381-3790f943df56"
def ident():return uuid.uuid4().hex
def sha(b):return hashlib.sha256(b).hexdigest()
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);root=Path(td.name)
        self.s=c.Collaboration(root/"artifacts");self.w=w.Workspaces(root/"git",self.s);self.j=m.Jobs(root/"jobs",self.w)
        self.project=ident();self.lane=ident();self.i=ident()
        self.raw={"a.py":b"def a():\n    return 1\n","b.py":b"def b():\n    return 1\n"}
        self.files={}
        for name,raw in self.raw.items():
            h=sha(raw);self.s.put(h,0,raw);self.s.seal(h,len(raw));self.files[name]=h
        self.base=self.w.create(self.project,self.files)["head"];self.w.fork(self.project,self.lane,self.base)
    def prepare(self,task="Change both functions"):
        return self.j.prepare(self.i,self.project,self.lane,self.base,task)
    def proposal(self):
        return json.dumps({"base":self.base,"replacements":{k:{"base_sha256":v,"source":"def "+k[0]+"():\n    return 2\n"} for k,v in self.files.items()}})
    def evidence(self,answer=None):
        v=self.j.get(self.i)
        return {"id":T,"cwd":str(self.w.lane(self.project,self.lane)),"status":{"type":"idle"},"turns":[{"id":V,"status":"completed","items":[{"type":"userMessage","content":[{"type":"text","text":v["prompt"]}]},{"type":"agentMessage","text":self.proposal() if answer is None else answer}]}]}
    def test_multifile(self):
        self.assertEqual(self.prepare()["state"],"prepared");self.assertTrue(self.prepare()["duplicate"])
        self.assertTrue(self.j.move(self.i,"prepared","sending",thread=T));self.assertFalse(self.j.move(self.i,"prepared","sending",thread=T))
        self.assertTrue(self.j.record(self.i,self.evidence()));v=self.j.status(self.i)
        self.assertEqual(v["state"],"ready");self.assertEqual(len(v["replacements"]),2)
        self.assertEqual(self.w.files(self.w.lane(self.project,self.lane)),self.files)
        result=self.j.apply(self.i,v["replacements"]);self.assertEqual(result["state"],"committed")
        self.assertEqual(self.j.status(self.i)["state"],"applied")
        self.assertEqual(self.w.files(self.w.main(self.project)),self.files)
        with self.assertRaises(ValueError):self.j.apply(self.i,v["replacements"])
    def test_lost_ack_and_bad_identity(self):
        self.prepare();self.j.move(self.i,"prepared","sending",thread=T);self.j.move(self.i,"sending","uncertain")
        bad=self.evidence();bad["turns"].append(bad["turns"][0]);self.assertFalse(self.j.record(self.i,bad))
        self.assertTrue(self.j.record(self.i,self.evidence()));self.assertEqual(self.j.status(self.i)["turn"],V)
    def test_invalid_source(self):
        self.prepare();self.j.move(self.i,"prepared","sending",thread=T)
        answer=json.dumps({"base":self.base,"replacements":{"b.py":{"base_sha256":self.files["b.py"],"source":"def broken("}}})
        self.assertTrue(self.j.record(self.i,self.evidence(answer)));self.assertEqual(self.j.status(self.i)["state"],"rejected")
    def test_wrong_path(self):
        with self.assertRaises(ValueError):m.decode(json.dumps({"base":self.base,"replacements":{"../outside.py":{"base_sha256":self.files["a.py"],"source":"pass"}}}),self.base,self.files)
if __name__=="__main__":unittest.main()
