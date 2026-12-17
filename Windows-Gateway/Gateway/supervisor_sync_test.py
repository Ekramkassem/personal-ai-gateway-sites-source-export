import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import supervisor_sync as s
import thread_dashboard as td
NEW="33333333-3333-4333-8333-333333333333"
def thread(i,count=2):
    return {"id":i,"cwd":str(td.BRAIN),"status":{"type":"notLoaded"},"forkedFromId":s.ORIGINAL if i!=s.ORIGINAL else None,"turns":[{"status":"completed","items":[{"type":"userMessage","content":[{"type":"text","text":str(k)}]},{"type":"agentMessage","text":"answer "+str(k)}]} for k in range(count)]}
class RPC:
    def __init__(self,broken=False):self.methods=[];self.broken=broken
    def request(self,method,params,seconds=20):
        self.methods.append(method)
        i=params.get("threadId")
        if method=="thread/read":return {"thread":thread(i,1 if i==s.INITIAL or (i==NEW and self.broken) else 2)}
        if method=="thread/goal/get":return {"goal":None}
        if method=="thread/fork":return {"thread":thread(NEW),"model":"gpt-6.3-astra","approvalPolicy":"never","sandbox":{"type":"readOnly","networkAccess":False}}
        raise AssertionError(method)
class Tests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name);(self.root/"Logs").mkdir();self.source=self.root/"source.jsonl";self.source.write_text("fixture new source")
        p=patch.object(s,"own_activity",return_value=False);self.activity=p.start();self.addCleanup(p.stop)
    def sync(self,rpc):return s.sync_with_rpc(rpc,self.root,self.source,self.root)
    def test_refresh_exact_history_once(self):
        rpc=RPC();r=self.sync(rpc);self.assertEqual(r["status"],"updated");self.assertEqual(s.pointer(self.root)["thread_id"],NEW)
        self.assertEqual(r["history"]["messages"],4)
        self.assertEqual(self.sync(rpc)["status"],"up_to_date");self.assertEqual(rpc.methods.count("thread/fork"),1)
    def test_no_fork_when_diverged(self):
        self.activity.return_value=True;rpc=RPC()
        self.assertEqual(self.sync(rpc)["status"],"diverged_review_required");self.assertEqual(rpc.methods,[])
    def test_mismatch_blocks_retry(self):
        rpc=RPC(True)
        with self.assertRaises(RuntimeError):self.sync(rpc)
        self.assertEqual(s.pointer(self.root)["thread_id"],s.INITIAL)
        self.assertEqual(self.sync(rpc)["status"],"fork_reconciliation_required")
        self.assertEqual(rpc.methods.count("thread/fork"),1)
    def test_reject_nonterminal_history(self):
        t=thread(s.ORIGINAL);t["turns"][0]["status"]="inProgress"
        with self.assertRaises(RuntimeError):s.summary(t)
if __name__=="__main__":unittest.main(verbosity=2)
