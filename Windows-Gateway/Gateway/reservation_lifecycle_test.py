import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import coordination as c
import reservation_lifecycle as r

class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name)/'locks.sqlite3'
        self.id = 'a'*32
    def begin(self, resources=('brain-write','heavy-work')):
        return r.begin(self.id,'test-owner',list(resources),db=self.db)
    def done(self, token, outcome='completed', stopped=True):
        return r.complete(self.id,token,outcome,work_stopped=stopped,db=self.db)
    def test_atomic_conflict_with_legacy(self):
        c.claim('legacy',['brain-write','heavy-work'],db=self.db)
        self.assertFalse(self.begin()['acquired'])
        self.assertEqual([x['resource'] for x in c.status(self.db)],['brain-write'])
        self.assertEqual(r.status(self.id,db=self.db)['state'],'waiting')
    def test_stable_id_no_duplicate_or_token_disclosure(self):
        a=self.begin(); b=self.begin()
        self.assertTrue(b['duplicate']); self.assertFalse(b['acquired'])
        self.assertNotIn(a['reservation_id'],json.dumps(b))
        with self.assertRaises(ValueError): self.begin(('desktop',))
    def test_renew_both_tables(self):
        a=self.begin()
        with c.transaction(self.db) as conn:
            conn.execute('UPDATE reservation_runs SET updated=0')
            conn.execute('UPDATE reservations SET updated=0')
        self.assertTrue(r.status(self.id,db=self.db)['review_required'])
        result=r.heartbeat(self.id,a['reservation_id'],db=self.db)
        self.assertTrue(result['renewed']);self.assertFalse(result['review_required'])
        self.assertTrue(all(not x['review_stale'] for x in c.status(self.db)))
    def test_terminal_replay_cannot_release_new_owner(self):
        a=self.begin(); token=a['reservation_id']; self.done(token)
        self.assertTrue(c.claim('other',['brain-write','heavy-work'],db=self.db)['acquired'])
        self.assertTrue(self.done(token)['duplicate'])
        self.assertEqual(len(c.status(self.db)),1)
        self.assertFalse(self.begin()['acquired'])
        with self.assertRaises(ValueError): self.done(token,'failed')
    def test_exact_token_and_stopped_required(self):
        a=self.begin()
        with self.assertRaises(ValueError):self.done('b'*32)
        with self.assertRaises(ValueError):self.done(a['reservation_id'],stopped=False)
        self.assertEqual(len(c.status(self.db)),1)
    def test_stale_no_theft(self):
        self.begin()
        with c.transaction(self.db) as conn:
            conn.execute('UPDATE reservation_runs SET updated=0')
            conn.execute('UPDATE reservations SET updated=0')
        self.assertTrue(r.status(self.id,db=self.db)['review_required'])
        self.assertFalse(r.begin('b'*32,'other',['brain-write'],db=self.db)['acquired'])
    def test_legacy_release_reassignment_detected(self):
        a=self.begin()
        with self.assertRaises(ValueError):c.finish(a['reservation_id'],db=self.db)
        # Simulate out-of-band damage, not an authorized release.
        with c.transaction(self.db) as conn:conn.execute('DELETE FROM reservations WHERE token=?',(a['reservation_id'],))
        c.claim('other',['brain-write'],db=self.db)
        self.assertTrue(r.status(self.id,db=self.db)['review_required'])
        with self.assertRaises(RuntimeError):self.done(a['reservation_id'])
        with self.assertRaises(RuntimeError):r.heartbeat(self.id,a['reservation_id'],db=self.db)
        self.assertEqual(c.status(self.db)[0]['owner'],'other')
    def test_complete_atomic_rollback(self):
        a=self.begin()
        with c.transaction(self.db) as conn:
            conn.execute("CREATE TRIGGER deny_terminal BEFORE UPDATE OF state ON reservation_runs BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        with self.assertRaises(Exception):self.done(a['reservation_id'])
        self.assertEqual(len(c.status(self.db)),1)
        self.assertEqual(r.status(self.id,db=self.db)['state'],'active')
    def test_managed_success(self):
        with r.managed(self.id,'test-owner',['desktop'],db=self.db,_interval=.01):
            self.assertEqual(len(c.status(self.db)),1)
            with c.transaction(self.db) as conn:
                conn.execute('UPDATE reservations SET updated=0')
                conn.execute('UPDATE reservation_runs SET updated=0')
            deadline=time.monotonic()+2
            while r.status(self.id,db=self.db)['review_required'] and time.monotonic()<deadline:time.sleep(.01)
            self.assertFalse(r.status(self.id,db=self.db)['review_required'])
        self.assertEqual(c.status(self.db),[])
        self.assertEqual(r.status(self.id,db=self.db)['state'],'completed')
    def test_managed_exception(self):
        with self.assertRaisesRegex(RuntimeError,'fixture'):
            with r.managed(self.id,'test-owner',['desktop'],db=self.db):raise RuntimeError('fixture')
        self.assertEqual(c.status(self.db),[])
        self.assertEqual(r.status(self.id,db=self.db)['state'],'failed')
    def test_managed_heartbeat_failure_is_not_success(self):
        with patch.object(r,'heartbeat',side_effect=OSError('fixture failure')):
            with self.assertRaisesRegex(RuntimeError,'heartbeat failed'):
                with r.managed(self.id,'test-owner',['desktop'],db=self.db,_interval=.01):time.sleep(.1)
        self.assertEqual(c.status(self.db),[])
        self.assertEqual(r.status(self.id,db=self.db)["state"],"failed")
    def test_process_exit_without_cleanup_never_steals(self):
        script="import os,sys,reservation_lifecycle as r; r.begin(sys.argv[1],'crashed',['brain-write'],db=sys.argv[2]); os._exit(7)"
        proc=subprocess.run([sys.executable,'-c',script,self.id,str(self.db)],cwd=Path(__file__).parent,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(proc.returncode,7)
        self.assertFalse(r.begin('b'*32,'other',['brain-write'],db=self.db)['acquired'])
    def test_parallel_processes(self):
        script="import json,sys,reservation_lifecycle as r; print(json.dumps(r.begin(sys.argv[1],sys.argv[1],['desktop'],db=sys.argv[2])))"
        workers=[subprocess.Popen([sys.executable,'-c',script,i*32,str(self.db)],cwd=Path(__file__).parent,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW) for i in 'ab']
        results=[]
        for p in workers:
            out,err=p.communicate(timeout=10);self.assertEqual(p.returncode,0,err);results.append(json.loads(out))
        self.assertEqual(sum(x['acquired'] for x in results),1)
        self.assertEqual(len(c.status(self.db)),1)

    def test_waiting_then_same_id_acquires_once(self):
        a=c.claim('legacy',['brain-write'],db=self.db)
        self.assertFalse(self.begin()['acquired'])
        self.assertEqual(r.status(self.id,db=self.db)['state'],'waiting')
        c.finish(a['reservation_id'],db=self.db)
        self.assertTrue(self.begin()['acquired'])
        self.assertFalse(self.begin()['acquired'])
    def test_workers_must_end_and_no_duplicate_dispatch(self):
        a=self.begin();t=a['reservation_id'];w='c'*32
        self.assertTrue(r.worker_begin(self.id,t,w,db=self.db)['launch_allowed'])
        self.assertFalse(r.worker_begin(self.id,t,w,db=self.db)['launch_allowed'])
        with self.assertRaises(RuntimeError):self.done(t)
        with self.assertRaises(ValueError):r.worker_complete(self.id,t,w,'completed',work_stopped=False,db=self.db)
        r.worker_complete(self.id,t,w,'failed',work_stopped=True,db=self.db)
        self.done(t,'failed')
        self.assertEqual(c.status(self.db),[])
    def test_local_process_recovery(self):
        script="import os,sys,reservation_lifecycle as r; x=r.begin(sys.argv[1],'crashed-pure',['desktop'],db=sys.argv[2],mode='local_pure'); assert x['acquired']; os._exit(7)"
        proc=subprocess.run([sys.executable,'-c',script,self.id,str(self.db)],cwd=Path(__file__).parent,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(proc.returncode,7)
        self.assertTrue(r.recover_local(self.id,db=self.db)['recovered'])
        self.assertEqual(r.status(self.id,db=self.db)['state'],'stopped')
        self.assertTrue(r.begin('b'*32,'other',['desktop'],db=self.db)['acquired'])
    def test_live_or_unknown_never_reclaimed(self):
        a=r.begin(self.id,'live',['desktop'],db=self.db,mode='local_pure')
        with c.transaction(self.db) as conn:conn.execute('UPDATE reservation_runs SET updated=0')
        self.assertFalse(r.recover_local(self.id,db=self.db)['recovered'])
        with patch.object(r,'process_identity',return_value=('unknown',None)):
            self.assertFalse(r.recover_local(self.id,db=self.db)['recovered'])
        self.done(a['reservation_id'])
    def test_external_and_child_scope_not_reclaimed(self):
        a=self.begin()
        self.assertFalse(r.recover_local(self.id,db=self.db)['recovered'])
        self.done(a['reservation_id'])
        b=r.begin('b'*32,'child-scope',['desktop'],db=self.db,mode='local')
        with patch.object(r,'process_identity',return_value=('dead',None)):
            self.assertFalse(r.recover_local('b'*32,db=self.db)['recovered'])
        self.assertEqual(len(c.status(self.db)),1)
    def test_task_id_and_recovery_no_steal(self):
        with r.managed(self.id,'test-owner',['desktop'],db=self.db,pure=True,task_id='d'*32) as a:
            self.assertEqual(a['task_id'],'d'*32)
            self.assertFalse(r.recover_local(self.id,db=self.db)['recovered'])
        self.assertEqual(r.status(self.id,db=self.db)['task_id'],'d'*32)

    def test_caller_stable_token_lost_response(self):
        a=r.begin(self.id,'test-owner',['desktop'],db=self.db,claim_token='e'*32)
        self.assertEqual(a['reservation_id'],'e'*32)
        b=r.begin(self.id,'test-owner',['desktop'],db=self.db,claim_token='e'*32)
        self.assertTrue(b['duplicate']);self.assertNotIn('e'*32,json.dumps(b))
        with self.assertRaises(ValueError):r.begin(self.id,'test-owner',['desktop'],db=self.db,claim_token='f'*32)
        self.done('e'*32)
    def test_t3_requires_exact_terminal_evidence(self):
        a=self.begin();t=a['reservation_id'];w='c'*32
        self.assertTrue(r.worker_begin(self.id,t,w,provider='t3',db=self.db)['launch_allowed'])
        self.assertFalse(r.worker_begin(self.id,t,w,provider='t3',thread_id='thread-123',provider_run_id='run-1',db=self.db)['launch_allowed'])
        with self.assertRaises(ValueError):r.worker_begin(self.id,t,w,provider='t3',thread_id='thread-123',provider_run_id='run-2',db=self.db)
        with self.assertRaises(ValueError):r.worker_complete(self.id,t,w,'completed',work_stopped=True,db=self.db)
        evidence={'thread_id':'thread-123','provider_run_id':'run-1','status':'completed','active_run_id':None,'pending_requests':0,'pending_background_tasks':0}
        for bad in ({'active_run_id':'run-1'},{'pending_requests':1},{'pending_background_tasks':1},{'provider_run_id':'run-2'},{'status':'running'}):
            with self.assertRaises(ValueError):r.worker_complete(self.id,t,w,'completed',work_stopped=True,evidence={**evidence,**bad},db=self.db)
        r.worker_complete(self.id,t,w,'completed',work_stopped=True,evidence=evidence,db=self.db)
        self.done(t)
    def test_actual_thirty_second_heartbeat(self):
        with r.managed(self.id,'heartbeat-clock',['desktop'],db=self.db):
            with c.transaction(self.db) as conn:
                before=conn.execute('SELECT updated FROM reservation_runs WHERE run_id=?',(self.id,)).fetchone()[0]
            deadline=time.monotonic()+35
            after=before
            while after==before and time.monotonic()<deadline:
                time.sleep(.25)
                with c.transaction(self.db) as conn:after=conn.execute('SELECT updated FROM reservation_runs WHERE run_id=?',(self.id,)).fetchone()[0]
            self.assertGreaterEqual(after-before,29)
            self.assertLess(after-before,35)
        self.assertEqual(r.status(self.id,db=self.db)['state'],'completed')
if __name__=='__main__':unittest.main(verbosity=2)
