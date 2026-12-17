import json,sqlite3,tempfile,unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
import dashboard as d
class Tests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory();self.addCleanup(td.cleanup)
        self.root=Path(td.name)
        for n in ("Memory","Config","Logs"):(self.root/n).mkdir()
        self.res=lambda:{"ram_available_gib":2,"disk_free_gib":10,"ram_total_gib":8,"memory_load_pct":75,"secret":"NEVER_PRINT"}
    def db(self,db,sql,params=()):
        with closing(sqlite3.connect(self.root/"Memory"/db)) as c:
            c.execute(sql,params);c.commit()
    def dispatch(self,values):
        self.db("plans.sqlite3","CREATE TABLE dispatch_journal(request_id TEXT,state TEXT,updated TEXT,receipt TEXT)")
        for i,raw in enumerate(values):self.db("plans.sqlite3","INSERT INTO dispatch_journal VALUES(?,?,?,?)",(str(i),"completed",str(i),raw))
    def snap(self):return d.snapshot(self.root,self.res)
    def test_missing_is_unknown_not_zero(self):
        s=self.snap();self.assertEqual(s["usage"]["status"],"missing_database")
        self.assertIsNone(s["usage"]["fields"]["input_tokens"]["sum"]);self.assertIsNone(s["usage"]["cost"])
        self.assertFalse((self.root/"Memory/plans.sqlite3").exists())
    def test_missing_table(self):
        self.db("plans.sqlite3","CREATE TABLE unrelated(secret TEXT)")
        self.assertEqual(self.snap()["usage"]["status"],"missing_table")
    def test_partial_usage(self):
        self.dispatch([json.dumps({"executed_model":"gpt-6-luna","usage":{"input_tokens":10,"output_tokens":0},"secret":"NEVER_PRINT"}),json.dumps({"executed_model":"gpt-6-luna","usage":{"input_tokens":5}}),json.dumps({"usage":None}),None])
        s=self.snap();u=s["usage"]
        self.assertEqual((u["runs_with_reported_usage"],u["runs_without_usage"]),(2,2))
        self.assertEqual(u["fields"]["input_tokens"],{"reported_runs":2,"sum":15})
        self.assertEqual(u["fields"]["output_tokens"],{"reported_runs":1,"sum":0})
        self.assertIsNone(u["fields"]["reasoning_tokens"]["sum"])
        self.assertNotIn("NEVER_PRINT",json.dumps(s))
    def test_invalid_receipts(self):
        self.dispatch(["not JSON",json.dumps({"usage":{"input_tokens":True}}),json.dumps({"usage":{"input_tokens":1,"cached_input_tokens":2}})])
        self.assertEqual(self.snap()["usage"]["invalid_receipts"],3)
    def test_bounded_sample(self):
        self.dispatch([None]*4)
        with patch.object(d,"MAX_ROWS",2):s=self.snap()
        self.assertTrue(s["usage"]["truncated"]);self.assertEqual(s["usage"]["sample_rows"],2)
    def test_no_raw_reservation_or_state(self):
        self.db("coordination.sqlite3","CREATE TABLE reservations(resource TEXT,token TEXT,owner TEXT)")
        self.db("coordination.sqlite3","INSERT INTO reservations VALUES(?,?,?)",("desktop","PRIVATE_TOKEN","PRIVATE_OWNER"))
        self.db("coordination.sqlite3","INSERT INTO reservations VALUES(?,?,?)",("<script>secret</script>","x","y"))
        s=self.snap();self.assertEqual(s["reservations"]["counts"],{"desktop":1,"other":1})
        self.assertNotIn("PRIVATE",json.dumps(s));self.assertNotIn("<script>",d.render(s))
    def test_render_escapes(self):
        s=self.snap();s["canonical_version"]="<script>bad</script>"
        rendered=d.render(s)
        self.assertIn("&lt;script&gt;",rendered);self.assertNotIn("<script>",rendered)
        self.assertIn("default-src 'none'",__import__("html").unescape(rendered));self.assertNotIn("http://",rendered)
        self.assertIn("<td>Input Tokens</td><td>Unknown</td><td>0</td>",rendered)
        self.assertNotIn("+tokens+",rendered)
    def test_publish_and_republish(self):
        s=self.snap();d.publish(s,self.root);d.publish(s,self.root)
        self.assertEqual(json.loads((self.root/"Logs/GatewayDashboard/snapshot.json").read_text()),s)
        self.assertIn("Personal AI Gateway",(self.root/"Logs/GatewayDashboard/index.html").read_text())
    def test_unknown_model_not_exposed(self):
        self.dispatch([json.dumps({"executed_model":"PRIVATE_ID","usage":{"input_tokens":1}})])
        s=self.snap();self.assertIn("unknown_or_other",s["usage"]["by_model"]);self.assertNotIn("PRIVATE_ID",json.dumps(s))
    def test_no_mutation(self):
        self.dispatch([None]);p=self.root/"Memory/plans.sqlite3";before=p.read_bytes();self.snap()
        self.assertEqual(before,p.read_bytes())
if __name__=="__main__":unittest.main(verbosity=2)
