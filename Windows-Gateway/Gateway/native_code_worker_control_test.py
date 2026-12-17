import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
import native_code_worker_control as c
class Store:
    def __init__(self,state="accepted"):self.state=state
    def status(self,i):return {"state":self.state}
class Task:
    def __init__(self):
        a=NS(Type=0,Path=str(c.PY),Arguments='"'+str(c.SCRIPT).replace("/","\\")+'"',WorkingDirectory=str(c.ROOT))
        self.Definition=NS(Principal=NS(UserId="YOSIF",LogonType=3,RunLevel=0),Actions=NS(Count=1,Item=lambda i:a),Triggers=NS(Count=0),Settings=NS(MultipleInstances=2))
        self.Enabled=True;self.State=3;self.runs=0
    def Run(self,args):self.runs+=1
class Tests(unittest.TestCase):
    def setUp(self):
        self.i="a"*32;self.task=Task();self.store=Store()
        p=patch.object(c,"require_user");p.start();self.addCleanup(p.stop)
    def test_valid(self):self.assertTrue(c.validate(self.task))
    def test_kick(self):
        self.assertTrue(c.kick(self.i,self.store,self.task)["start_requested"]);self.assertEqual(self.task.runs,1)
    def test_terminal_no_kick(self):
        self.store.state="completed";self.assertFalse(c.kick(self.i,self.store,self.task)["start_requested"]);self.assertEqual(self.task.runs,0)
    def test_running_no_kick(self):
        self.task.State=4;self.assertEqual(c.kick(self.i,self.store,self.task)["worker"],"running");self.assertEqual(self.task.runs,0)
    def test_wrong_principal(self):
        self.task.Definition.Principal.RunLevel=1
        with self.assertRaises(ValueError):c.kick(self.i,self.store,self.task)
    def test_wrong_action(self):
        self.task.Definition.Actions.Count=2
        with self.assertRaises(ValueError):c.kick(self.i,self.store,self.task)
    def test_wrong_trigger(self):
        self.task.Definition.Triggers.Count=1
        with self.assertRaises(ValueError):c.kick(self.i,self.store,self.task)
    def test_unknown_ack(self):
        with patch.object(self.task,"Run",side_effect=OSError):
            self.assertIsNone(c.kick(self.i,self.store,self.task)["start_requested"])
if __name__=="__main__":unittest.main()
