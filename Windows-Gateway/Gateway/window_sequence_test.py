"""Deterministic orchestration tests: never control the physical desktop."""
import unittest
from copy import deepcopy
import window_sequence as s

def batch(i):
    return {"exe":"notepad.exe","title":f"Fixture {i}","hwnd":i,"pid":100+i,"created":1234.5+i,"steps":[{"action":"observe"}]}
def receipt(p):
    return {"target":{"exe":p["exe"],"title":p["title"],"hwnd":p["hwnd"],"pid":p["expected_pid"],"created":p["expected_created"]},"results":[{"action":x["action"],"ok":True} for x in p["steps"]]}

class Tests(unittest.TestCase):
    def setUp(self):self.plan=[batch(1),batch(2),batch(3)]
    def test_success_order_and_identity(self):
        seen=[]
        def dispatch(p):
            seen.append(p)
            return receipt(p)
        r=s.execute(self.plan,dispatch)
        self.assertTrue(r["ok"])
        self.assertEqual([p["hwnd"] for p in seen],[1,2,3])
        self.assertEqual([p["expected_pid"] for p in seen],[101,102,103])
    def test_prevalidate_every_batch(self):
        self.plan[-1]["steps"]=[{"action":"shell"}]
        with self.assertRaises(ValueError):s.execute(self.plan,lambda p:self.fail("Dispatch"))
    def test_cancel_stops_next_batch(self):
        seen=[]
        def dispatch(p):
            seen.append(p)
            return receipt(p)
        r=s.execute(self.plan,dispatch,lambda:len(seen)>0)
        self.assertEqual((len(seen),len(r["completed"]),r["failure"]["error"]),(1,1,"cancelled"))
    def test_failure_stops_and_retains_completed(self):
        seen=[]
        def dispatch(p):
            seen.append(p)
            return receipt(p) if len(seen)==1 else {"ok":False,"error":"Local consent denied"}
        r=s.execute(self.plan,dispatch)
        self.assertEqual((r["failed_batch"],len(r["completed"]),len(seen)),(1,1,2))
        self.assertTrue(r["inspect_before_retry"])
    def test_identity_mismatch_stops(self):
        def dispatch(p):
            r=receipt(p);r["target"]["created"]+=1
            return r
        r=s.execute(self.plan,dispatch)
        self.assertFalse(r["ok"]);self.assertEqual(r["completed"],[])
    def test_incomplete_receipt_stops(self):
        def dispatch(p):
            r=receipt(p);r["results"]=[]
            return r
        self.assertFalse(s.execute(self.plan,dispatch)["ok"])
    def test_exception_stops(self):
        def dispatch(p):raise TimeoutError()
        r=s.execute(self.plan,dispatch)
        self.assertEqual(r["failure"]["error"],"TimeoutError")
        self.assertTrue(r["inspect_before_retry"])
    def test_bounds_and_identity(self):
        for k,v in (("pid",True),("hwnd",0),("created",float("inf")),("exe","../x.exe"),("title","")):
            p=deepcopy(self.plan);p[0][k]=v
            with self.assertRaises(ValueError):s.validate(p)
        with self.assertRaises(ValueError):s.validate([batch(i) for i in range(1,5)])
        p=deepcopy(self.plan);p[0]["steps"]=[{"action":"observe"}]*11
        with self.assertRaises(ValueError):s.validate(p)
    def test_payload_budget(self):
        self.plan[0]["steps"]=[{"action":"insert_text","text":"x"*33000}]
        with self.assertRaises(ValueError):s.validate(self.plan)
    def test_caller_mutation_does_not_change_plan(self):
        def dispatch(p):
            self.plan[1]["pid"]=999
            return receipt(p)
        self.assertEqual(s.execute(self.plan,dispatch)["completed"][1]["target"]["pid"],102)
if __name__=="__main__":unittest.main(verbosity=2)
