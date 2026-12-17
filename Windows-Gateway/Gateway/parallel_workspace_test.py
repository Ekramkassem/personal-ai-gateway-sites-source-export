import tempfile,uuid,unittest,hashlib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import parallel_workspace as w
import code_collaboration as c
def ident():return uuid.uuid4().hex
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup);root=Path(td.name)
        self.store=c.Collaboration(root/"store");self.ws=w.Workspaces(root/"git",self.store)
        self.i=ident();self.a=ident();self.b=ident()
        self.base={"a.py":self.blob(b"def a():\n    return 1\n"),"b.py":self.blob(b"def b():\n    return 1\n")}
        self.head=self.ws.create(self.i,self.base)["head"]
        self.ws.fork(self.i,self.a,self.head);self.ws.fork(self.i,self.b,self.head)
    def blob(self,raw):
        h=hashlib.sha256(raw).hexdigest()
        if raw:self.store.put(h,0,raw)
        self.store.seal(h,len(raw));return h
    def proposal(self,name,raw):return {name:{"base_sha256":self.base[name],"new_sha256":self.blob(raw)}}
    def test_parallel_disjoint_merge(self):
        x=self.proposal("a.py",b"def a():\n    return 2\n");y=self.proposal("b.py",b"def b():\n    return 3\n")
        with ThreadPoolExecutor(2) as ex:
            f=ex.submit(self.ws.apply,self.i,self.a,self.head,x);g=ex.submit(self.ws.apply,self.i,self.b,self.head,y)
            aa=f.result();bb=g.result()
        self.assertEqual(aa["state"],"committed");self.assertEqual(bb["state"],"committed")
        first=self.ws.merge(self.i,self.a,self.head,aa["head"])
        second=self.ws.merge(self.i,self.b,first["head"],bb["head"])
        self.assertEqual(second["state"],"merged")
        self.assertEqual(second["files"],{"a.py":x["a.py"]["new_sha256"],"b.py":y["b.py"]["new_sha256"]})
    def test_conflict_rollback(self):
        a=self.ws.apply(self.i,self.a,self.head,self.proposal("a.py",b"def a():\n    return 2\n"))
        b=self.ws.apply(self.i,self.b,self.head,self.proposal("a.py",b"def a():\n    return 3\n"))
        first=self.ws.merge(self.i,self.a,self.head,a["head"])
        result=self.ws.merge(self.i,self.b,first["head"],b["head"])
        self.assertEqual(result["state"],"conflict");self.assertEqual(self.ws.files(self.ws.main(self.i)),first["files"])
        self.assertEqual(self.ws.head(self.ws.main(self.i)),first["head"])
    def test_multi_file_and_stale(self):
        changes={**self.proposal("a.py",b"def a():\n    return 2\n"),**self.proposal("b.py",b"def b():\n    return 2\n")}
        a=self.ws.apply(self.i,self.a,self.head,changes);self.assertEqual(a["state"],"committed")
        self.assertEqual(self.ws.apply(self.i,self.a,self.head,changes)["state"],"conflict")
    def test_syntax_before_writes(self):
        changes={**self.proposal("a.py",b"def a():\n    return 2\n"),**self.proposal("b.py",b"def broken(")}
        with self.assertRaises(SyntaxError):self.ws.apply(self.i,self.a,self.head,changes)
        self.assertEqual(self.ws.files(self.ws.lane(self.i,self.a)),self.base)
    def test_dirty_lane_refused(self):
        (self.ws.lane(self.i,self.a)/"a.py").write_text("# external change")
        with self.assertRaises(ValueError):self.ws.apply(self.i,self.a,self.head,self.proposal("a.py",b"pass\n"))
    def test_wrong_path(self):
        with self.assertRaises(ValueError):self.ws.create(ident(),{"../outside.py":self.base["a.py"]})
if __name__=="__main__":unittest.main(verbosity=2)
