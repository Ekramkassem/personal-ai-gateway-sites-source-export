import unittest,tempfile,uuid,sqlite3

from pathlib import Path

import completion_notify as n



class CompletionTests(unittest.TestCase):

    def setUp(self):

        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)

        self.db=Path(self.tmp.name)/"test.sqlite"

        self.queue=[];self.sent=[];self.sleeps=[]

        self.cfg={"SENDER":"test@example.invalid"}

        self.i=uuid.uuid4().hex

    def send(self,c,m):

        self.sent.append(m);return "accepted",None

    def run_notify(self,p="BRAIN",s="completed",i=None,**kw):

        opts=dict(db=self.db,config=lambda:self.cfg,send=self.send,sleep=self.sleeps.append,start=self.queue.append)

        opts.update(kw);return n.notify(p,i or self.i,s,**opts)

    def test_brain(self):

        self.assertEqual(self.run_notify()["mail_status"],"queued")

        self.assertFalse(self.sent);self.queue.pop()()

        self.assertEqual(self.sleeps,[10])

        self.assertEqual(self.sent[0]["To"],n.RECIPIENT)

        self.assertEqual(self.sent[0]["Subject"],n.SUBJECTS["BRAIN"])

        self.assertEqual(self.sent[0].get_content().splitlines()[:3],["Project: BRAIN","Run: "+self.i,"Status: "+n.STATUSES["completed"]])

        self.assertEqual(len(self.sent[0].get_content().splitlines()),4)

        self.assertEqual(self.run_notify()["mail_status"],"accepted")

        self.assertFalse(self.queue)

    def test_gateway(self):

        self.run_notify("GATEWAY","stopped");self.queue.pop()()

        self.assertEqual(self.sent[0]["Subject"],"check chatgpt and respond to it | Gateway")

        self.assertEqual(self.sent[0].get_content().splitlines()[0],"Project: Gateway")

        self.assertEqual(self.sent[0].get_content().splitlines()[2],"Status: "+n.STATUSES["stopped"])

    def test_no_sender(self):

        self.assertEqual(self.run_notify(config=lambda:None)["reason"],"sender_not_configured")

        self.assertEqual(self.run_notify()["mail_status"],"failed")

        self.assertFalse(self.queue)

    def test_duplicate_and_binding(self):

        self.run_notify();self.assertTrue(self.run_notify()["duplicate"])

        self.assertEqual(len(self.queue),1)

        with self.assertRaises(ValueError):self.run_notify("GATEWAY")

        with self.assertRaises(ValueError):self.run_notify(s="stopped")

        self.queue[0]();self.queue[0]();self.assertEqual(len(self.sent),1)

    def test_uncertain_no_retry(self):

        def lost(c,m):self.sent.append(m);raise TimeoutError()

        self.run_notify(send=lost);self.queue.pop()()

        self.assertEqual(self.run_notify()["mail_status"],"uncertain")

        self.assertFalse(self.queue);self.assertEqual(len(self.sent),1)

    def test_failure(self):

        self.run_notify(s="failed",send=lambda c,m:("failed","smtp_rejected"))

        self.queue.pop()();self.assertEqual(self.run_notify(s="failed")["mail_status"],"failed")

    def test_reject_fields(self):

        for p,s,i in [("other","completed",self.i),("BRAIN","arbitrary",self.i),("BRAIN","completed","free text")]:

            with self.assertRaises(ValueError):self.run_notify(p,s,i)

        with self.assertRaises(TypeError):self.run_notify(recipient="other@example.invalid")

        self.assertFalse(self.queue)

    def test_interrupted_queue(self):

        self.run_notify()

        self.assertEqual(self.run_notify()["mail_status"],"queued")

        self.assertEqual(len(self.queue),1)

    def test_abandoned_queue_is_not_retried(self):
        self.run_notify()
        with n.transaction(self.db) as c:
            c.execute("UPDATE completion_notifications SET created=? WHERE run_id=?",("2000-01-01T00:00:00+00:00",self.i))
        self.assertEqual(self.run_notify()["mail_status"],"uncertain")
        self.queue.pop()()
        self.assertFalse(self.sent)
    def test_crash_at_attempt(self):

        def crash(c,m):raise SystemExit()

        self.run_notify(send=crash)

        with self.assertRaises(SystemExit):self.queue.pop()()

        self.assertEqual(self.run_notify()["mail_status"],"uncertain")

        self.assertFalse(self.queue)

if __name__=="__main__":unittest.main()
