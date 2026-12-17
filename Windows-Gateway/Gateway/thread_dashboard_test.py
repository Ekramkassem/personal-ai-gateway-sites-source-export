import json,tempfile,unittest
from pathlib import Path
import thread_dashboard as d
I="12345678-1234-1234-1234-123456789abc"
J="22345678-1234-1234-1234-123456789abc"
K="32345678-1234-1234-1234-123456789abc"
def meta(i,cwd,**kw):return {"type":"session_meta","timestamp":"2026-12-13T10:00:00Z","payload":{"id":i,"cwd":str(cwd),"timestamp":"2026-12-13T10:00:00Z","model_provider":"openai","originator":"T3 Code",**kw}}
def msg(i,tid,mid,text,role="AgentMessage"):
    return {"type":"event_msg","timestamp":"2026-12-13T10:01:00Z","payload":{"type":"item_completed","thread_id":i,"turn_id":tid,"item":{"type":role,"id":mid,"content":[{"type":"Text","text":text}]}}}
def usage(i,tid,rid,m,n):
    return {"type":"token_usage_record","timestamp":"2026-12-13T10:02:00Z","payload":{"thread_id":i,"turn_id":tid,"response_id":rid,"model":m,"usage":{"input_tokens":n,"cached_input_tokens":n//2,"output_tokens":2,"reasoning_output_tokens":1,"total_tokens":n+2},"thread_token_usage":{"total_tokens":999999}}}
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.root=Path(td.name);self.home=self.root/".codex";self.active=self.home/"sessions/2026/12/13";self.arch=self.home/"archived_sessions"
        self.active.mkdir(parents=True);self.arch.mkdir()
        self.brain=self.root/"brain";self.brain.mkdir();(self.root/"Logs").mkdir()
    def log(self,name,rows,archive=False):
        p=(self.arch if archive else self.active)/("rollout-"+name+".jsonl")
        p.write_text("".join(json.dumps(x)+"\n" for x in rows),encoding="utf-8");return p
    def scan(self):return d.collect(self.home,[("BRAIN",self.brain)])
    def test_recorded_models_not_cumulative(self):
        self.log("a",[meta(I,self.brain),msg(I,"t","m","Astra answer"),usage(I,"t","r1","gpt-6.3-astra",10),usage(I,"t","r2","gpt-6-luna",5)])
        s=self.scan();self.assertEqual(s["by_model"]["gpt-6.3-astra"]["fields"]["total_tokens"]["sum"],12)
        self.assertEqual(s["by_model"]["gpt-6-luna"]["fields"]["total_tokens"]["sum"],7)
        self.assertEqual(len(s["threads"][0]["messages"]),1)
    def test_fork_cutoff_inherits_not_counts(self):
        p=self.log("a",[meta(I,self.brain),msg(I,"t","m","old answer"),usage(I,"t","r","gpt-6.3-astra",10)])
        offset=p.stat().st_size
        with p.open("a",encoding="utf-8") as f:
            for x in [msg(I,"t2","m2","AFTER_FORK"),usage(I,"t2","r2","gpt-6-luna",9)]:f.write(json.dumps(x)+"\n")
        self.log("b",[meta(J,self.brain,forked_from_id=I,history_base={"thread_id":I,"end_byte_offset":offset}),msg(J,"new","n","new answer"),usage(J,"new","r3","gpt-6.3-astra",3)])
        s=self.scan();t=next(t for t in s["threads"] if t["id"]==J)
        self.assertEqual([m["text"] for m in t["inherited_messages"]],["old answer"])
        self.assertEqual(t["inherited_usage"]["gpt-6.3-astra"]["fields"]["total_tokens"]["sum"],12)
        self.assertEqual(t["usage"]["gpt-6.3-astra"]["fields"]["total_tokens"]["sum"],5)
        self.assertEqual(s["by_model"]["gpt-6.3-astra"]["fields"]["total_tokens"]["sum"],17)
    def test_duplicate_response_and_archive(self):
        rows=[meta(I,self.brain),usage(I,"t","r","gpt-6-luna",10),usage(I,"t","r","gpt-6-luna",10)]
        self.log("a",rows);self.log("b",rows,True)
        s=self.scan();self.assertEqual(s["coverage"]["duplicate_session_files"],1);self.assertEqual(s["coverage"]["duplicate_usage_records"],1)
        self.assertEqual(s["by_model"]["gpt-6-luna"]["responses"],1)
    def test_conflict_excluded(self):
        self.log("a",[meta(I,self.brain),usage(I,"t","r","gpt-6-luna",10),usage(I,"t","r","gpt-6-luna",20)])
        s=self.scan();self.assertEqual(s["coverage"]["conflicting_response_ids"],1);self.assertEqual(s["by_model"],{})
    def test_scope_and_privacy(self):
        self.log("outside",[meta(K,self.root/"unrelated"),msg(K,"t","m","OUTSIDE_SECRET")])
        self.log("a",[meta(I,self.brain),msg(I,"t","m","<script>visible</script>"),{"type":"response_item","payload":{"type":"reasoning","text":"PRIVATE_REASONING"}},{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","output":"PRIVATE_COMMAND"}}}])
        s=self.scan();t=s["threads"][0];page=d.thread_page(s,t,1)
        self.assertEqual(len(s["threads"]),1);self.assertIn("&lt;script&gt;visible&lt;/script&gt;",page)
        import ui_theme as ui
        self.assertEqual(page.count("<script>"),1)
        self.assertIn("<script>"+ui.SCRIPT+"</script>",page)
        self.assertIn(ui.CSP,__import__("html").unescape(page))
        for token in ("OUTSIDE_SECRET","PRIVATE_REASONING","PRIVATE_COMMAND"):self.assertNotIn(token,page+json.dumps(d.summary(s)))
        self.assertNotIn("visible",json.dumps(d.summary(s)))
    def test_missing_parent(self):
        self.log("a",[meta(I,self.brain,forked_from_id=J,history_base={"thread_id":J,"end_byte_offset":100})])
        s=self.scan();self.assertFalse(s["threads"][0]["inheritance_complete"]);self.assertTrue(s["coverage"]["partial"])
    def test_invalid_record_unknown(self):
        bad=usage(I,"t","r","gpt-6-luna",10);bad["payload"]["usage"]["total_tokens"]=999
        self.log("a",[meta(I,self.brain),bad,msg(I,"t","m","visible")])
        s=self.scan();self.assertEqual(s["by_model"],{});self.assertTrue(s["coverage"]["partial"])
        self.assertIn("Unknown, not zero",d.thread_page(s,s["threads"][0],1))
    def test_publish_and_no_mutation(self):
        p=self.log("a",[meta(I,self.brain),msg(I,"t","m","visible")]);before=p.read_bytes()
        s=self.scan();r=d.publish(s,self.root)
        self.assertEqual(before,p.read_bytes());self.assertEqual(r["threads"],1)
        folder=self.root/"Logs/Threads";self.assertTrue((folder/"index.html").is_file())
        self.assertIn("visible",(folder/r["generation"]/(I+"-1.html")).read_text(encoding="utf-8"))
        self.assertNotIn("visible",(folder/"snapshot.json").read_text(encoding="utf-8"))
if __name__=="__main__":unittest.main(verbosity=2)
