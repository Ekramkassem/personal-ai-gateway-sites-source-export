import hashlib,json,tempfile,unittest,uuid
from pathlib import Path
import native_code_proposal as c
import code_collaboration as m
T="01a27079-749b-73b1-81f3-692c695be6a9"
V="01a27079-97ef-7990-bf21-27702a330054"
W="01a2707d-6652-7030-a9b6-1f83ed03aa90"
def sha(b):return hashlib.sha256(b).hexdigest()
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.store=m.Collaboration(self.root/"store")
        self.w=uuid.uuid4().hex;self.store.allocate(self.w);self.base=b"def clamp(v,lo,hi):\n    return v\n"
        self.h=sha(self.base);self.store.put(self.h,0,self.base);self.store.seal(self.h,len(self.base));self.store.apply(self.w,"a.py",None,self.h)
        self.p=c.prompt(uuid.uuid4().hex,"Implement clamp","a.py",self.h,self.base.decode())
    def turn(self,tid=V,text=None,state="completed",answer="verified"):
        return {"id":tid,"status":state,"items":[{"type":"userMessage","content":[{"type":"text","text":self.p if text is None else text}]},{"type":"agentMessage","text":answer}]}
    def thread(self,*turns,state="idle"):
        return {"id":T,"status":{"type":state},"cwd":str(self.root),"turns":list(turns)}
    def recover(self,t,known=None,partial=""):
        return c.recover_exact(t,T,self.root,self.p,known,partial)
    def test_exact_unknown_turn(self):
        v=self.recover(self.thread(self.turn(W,"unrelated"),self.turn()))
        self.assertEqual(v["turn"],V);self.assertEqual(v["answer"],"verified")
    def test_duplicate_match(self):self.assertIsNone(self.recover(self.thread(self.turn(),self.turn(W))))
    def test_no_match(self):self.assertIsNone(self.recover(self.thread(self.turn(text=self.p+"x"))))
    def test_wrong_known_id(self):self.assertIsNone(self.recover(self.thread(self.turn()),W))
    def test_active(self):self.assertIsNone(self.recover(self.thread(self.turn(),state="active")))
    def test_wrong_cwd(self):
        t=self.thread(self.turn());t["cwd"]=str(self.root/"wrong");self.assertIsNone(self.recover(t))
    def test_wrong_thread(self):
        t=self.thread(self.turn());t["id"]=W;self.assertIsNone(self.recover(t))
    def test_nonterminal(self):self.assertIsNone(self.recover(self.thread(self.turn(state="inProgress"))))
    def test_partial_retained(self):
        v=self.recover(self.thread(self.turn(state="interrupted",answer="a")),partial="abc")
        self.assertTrue(v["partial_preserved"]);self.assertEqual(v["answer"],"abc")
    def test_missing_final_completed(self):
        self.assertIsNone(self.recover(self.thread(self.turn(answer="")),partial="abc"))
    def proposal(self,source="def clamp(v,lo,hi):\n    return lo if v<lo else hi if v>hi else v\n",path="a.py",h=None):
        return json.dumps({"path":path,"base_sha256":h or self.h,"source":source})
    def test_publish_staged(self):
        v=c.publish(self.store,self.w,"a.py",self.h,self.proposal());self.assertEqual(v["state"],"applied")
        self.assertEqual(self.store.snapshot(self.w,"a.py")["sha256"],v["artifact"])
    def test_conflict(self):
        self.store.target(self.w,"a.py").write_bytes(b"# outside")
        v=c.publish(self.store,self.w,"a.py",self.h,self.proposal());self.assertEqual(v["state"],"conflict")
    def test_wrong_path(self):
        with self.assertRaises(ValueError):c.decode_proposal(self.proposal(path="b.py"),"a.py",self.h)
    def test_wrong_hash(self):
        with self.assertRaises(ValueError):c.decode_proposal(self.proposal(h="0"*64),"a.py",self.h)
    def test_duplicate_keys(self):
        with self.assertRaises(ValueError):c.decode_proposal('{"path":"a.py","path":"b.py"}',"a.py",self.h)
    def test_syntax(self):
        with self.assertRaises(SyntaxError):c.decode_proposal(self.proposal(source="def bad("),"a.py",self.h)
    def test_prompt_hash(self):
        with self.assertRaises(ValueError):c.prompt(uuid.uuid4().hex,"task","a.py",self.h,"different")
if __name__=="__main__":unittest.main(verbosity=2)
