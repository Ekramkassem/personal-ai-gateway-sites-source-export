"""Opt-in durable task reservations using the existing cooperative lock table.

No age-based reclamation. External callers must confirm their own work and all
workers have stopped before completion. This is not an authorization boundary.
The managed context is ONLY for synchronous work with no detached descendants.
"""
import json
import os
import ctypes
import re
import secrets
import threading
import time
from contextlib import contextmanager

import coordination as c

TERMINAL = frozenset(('completed', 'failed', 'stopped'))
HEARTBEAT_SECONDS = 30


def _table(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS reservation_runs(
        run_id TEXT PRIMARY KEY, owner TEXT NOT NULL, token TEXT NOT NULL UNIQUE,
        resources TEXT NOT NULL, state TEXT NOT NULL,
        created REAL NOT NULL, updated REAL NOT NULL)''')
    columns={r[1] for r in conn.execute('PRAGMA table_info(reservation_runs)')}
    for name,decl in (("task_id","TEXT"),("mode","TEXT NOT NULL DEFAULT 'external'"),("pid","INTEGER"),("birth","TEXT")):
        if name not in columns:conn.execute('ALTER TABLE reservation_runs ADD COLUMN '+name+' '+decl)
    conn.execute('''CREATE TABLE IF NOT EXISTS reservation_workers(run_id TEXT NOT NULL,worker_id TEXT NOT NULL,state TEXT NOT NULL,updated REAL NOT NULL,PRIMARY KEY(run_id,worker_id))''')
    columns={r[1] for r in conn.execute('PRAGMA table_info(reservation_workers)')}
    for name,decl in (("provider","TEXT NOT NULL DEFAULT 'caller'"),("thread_id","TEXT"),("provider_run_id","TEXT"),("terminal_evidence","TEXT")):
        if name not in columns:conn.execute('ALTER TABLE reservation_workers ADD COLUMN '+name+' '+decl)


def _id(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('Expected a stable 32-hex ID')


def _row(conn, run_id):
    row = conn.execute('SELECT * FROM reservation_runs WHERE run_id=?', (run_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown run')
    return row


def _owns(conn, row):
    held = c.owned_rows(conn,row['token'])
    return [(r['resource'], r['owner']) for r in held] == [(r, row['owner']) for r in json.loads(row['resources'])]


def _public(conn, row, now):
    active = row['state'] == 'active'
    workers=[dict(w) for w in conn.execute('SELECT worker_id,state,provider,thread_id,provider_run_id FROM reservation_workers WHERE run_id=? ORDER BY worker_id',(row['run_id'],))]
    return {'run_id': row['run_id'], 'owner': row['owner'],
            'resources': json.loads(row['resources']), 'state': row['state'],
            'task_id':row['task_id'] or row['run_id'],'mode':row['mode'],'workers':workers,
            'age_seconds': max(0, round(now-row['updated'])),
            'review_required': active and (now-row['updated'] > 3*HEARTBEAT_SECONDS or not _owns(conn, row)),
            'automatic_reclaim': row['mode']=='local_pure' and active,'reclaim_requires_os_exit_proof':True}


def begin(run_id, owner, resources, *, db=c.DB, task_id=None, mode='external', persist_waiting=True, claim_token=None):
    """Atomically bind a new task ID to reservations; replay never acquires twice."""
    _id(run_id)
    if not isinstance(owner, str) or not re.fullmatch('[A-Za-z0-9_-]{1,64}', owner):
        raise ValueError('Invalid owner label')
    resources = c.validate_resources(resources)
    if claim_token is not None:
        _id(claim_token)
        if mode!='external':raise ValueError('Explicit token only for external runs')
    task_id=task_id or run_id
    _id(task_id)
    if mode not in ('external','local','local_pure'):raise ValueError('Invalid mode')
    pid=os.getpid() if mode!='external' else None
    birth=process_identity(pid)[1] if pid is not None else None
    if mode=='local_pure' and birth is None:raise RuntimeError('Cannot establish process identity')
    encoded = json.dumps(resources, separators=(',', ':'))
    with c.transaction(db) as conn:
        _table(conn)
        now = time.time()
        old = conn.execute('SELECT * FROM reservation_runs WHERE run_id=?', (run_id,)).fetchone()
        if old is not None:
            if old['owner'] != owner or old['resources'] != encoded or (old['task_id'] or run_id)!=task_id or old['mode']!=mode:
                raise ValueError('Run ID already bound to another task')
            if claim_token is not None and not secrets.compare_digest(old['token'],claim_token):raise ValueError('Run ID already bound to different ownership token')
            if old['state']!='waiting':return {**_public(conn, old, now), 'acquired': False, 'duplicate': True}
        if old is None and claim_token is not None and (c.owned_rows(conn,claim_token) or conn.execute('SELECT 1 FROM reservation_runs WHERE token=?',(claim_token,)).fetchone()):raise ValueError('Reservation ID already used')
        conflicts = [c.public(row, now) for row in conn.execute('SELECT * FROM reservations ORDER BY resource') if row['resource'] in c.exclusive(resources)]
        if conflicts:
            if old is None and persist_waiting:
                conn.execute('INSERT INTO reservation_runs(run_id,owner,token,resources,state,created,updated,task_id,mode,pid,birth) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(run_id,owner,claim_token or secrets.token_hex(16),encoded,'waiting',now,now,task_id,mode,pid,birth))
            return {'run_id':run_id,'state':'waiting','acquired': False, 'duplicate': False, 'conflicts': conflicts}
        token = old['token'] if old is not None else (claim_token or secrets.token_hex(16))
        c.insert_owned(conn,resources,owner,token,now)
        if old is None:
            conn.execute('INSERT INTO reservation_runs(run_id,owner,token,resources,state,created,updated,task_id,mode,pid,birth) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(run_id,owner,token,encoded,'active',now,now,task_id,mode,pid,birth))
        else:
            conn.execute("UPDATE reservation_runs SET state='active',updated=?,pid=?,birth=? WHERE run_id=?",(now,pid,birth,run_id))
        return {**_public(conn, _row(conn, run_id), now), 'acquired': True, 'duplicate': False, 'reservation_id': token}


def _authorized(conn, run_id, token):
    row = _row(conn, run_id)
    if not secrets.compare_digest(row['token'], token):
        raise ValueError('Wrong reservation for this run')
    return row


def heartbeat(run_id, reservation_id, *, db=c.DB):
    """Renew all resources and the task journal in the same transaction."""
    _id(run_id); _id(reservation_id)
    with c.transaction(db) as conn:
        _table(conn)
        row = _authorized(conn, run_id, reservation_id)
        if row['state'] != 'active' or not _owns(conn, row):
            raise RuntimeError('Run not active or ownership changed; review required')
        now = time.time()
        c.renew_owned(conn,reservation_id,now)
        conn.execute('UPDATE reservation_runs SET updated=? WHERE run_id=?', (now, run_id))
        return {**_public(conn, _row(conn, run_id), now), 'renewed': True}


def complete(run_id, reservation_id, outcome, *, work_stopped, db=c.DB):
    """Record a caller-confirmed terminal result and release only its exact locks.

    Replays of the same completion return the durable terminal receipt. No
    external work is stopped or inferred to have ended by this function.
    """
    _id(run_id); _id(reservation_id)
    if outcome not in TERMINAL or work_stopped is not True:
        raise ValueError('Terminal outcome and confirmed stopped work required')
    with c.transaction(db) as conn:
        _table(conn)
        row = _authorized(conn, run_id, reservation_id)
        now = time.time()
        if row['state'] != 'active':
            if row['state'] != outcome:
                raise ValueError('Terminal outcome is immutable')
            return {**_public(conn, row, now), 'released': True, 'duplicate': True}
        if not _owns(conn, row):
            raise RuntimeError('Ownership changed; review required')
        if conn.execute("SELECT 1 FROM reservation_workers WHERE run_id=? AND state='active'",(run_id,)).fetchone():raise RuntimeError('Worker still active or unconfirmed')
        c.delete_owned(conn,reservation_id,row['owner'])
        conn.execute('UPDATE reservation_runs SET state=?,updated=? WHERE run_id=?', (outcome, now, run_id))
        return {**_public(conn, _row(conn, run_id), now), 'released': True, 'duplicate': False}


def status(run_id, *, db=c.DB):
    _id(run_id)
    with c.transaction(db) as conn:
        _table(conn)
        return _public(conn, _row(conn, run_id), time.time())


@contextmanager
def managed(run_id, owner, resources, *, db=c.DB, _interval=HEARTBEAT_SECONDS,task_id=None,pure=False):
    """Heartbeat during strictly synchronous work, release on normal/exception exit.

    Never use around detached subprocesses, async work that outlives the context,
    or external workers. A process crash leaves its reservation for review.
    """
    if not isinstance(_interval, (int, float)) or not 0 < _interval <= HEARTBEAT_SECONDS:
        raise ValueError('Invalid heartbeat interval')
    resources=c.validate_resources(resources)
    recover_pure_conflicts(resources,db=db)
    result = begin(run_id, owner, resources, db=db,task_id=task_id,mode='local_pure' if pure else 'local',persist_waiting=False)
    if not result['acquired']:
        if result.get('duplicate'):
            raise RuntimeError('Existing run; reconcile, do not re-execute')
        raise c.ResourceBusy(result['conflicts'])
    token = result['reservation_id']
    stop = threading.Event()
    errors = []
    def beat():
        while not stop.wait(_interval):
            try:
                heartbeat(run_id, token, db=db)
            except Exception as exc:
                errors.append(exc)
                return
    worker = threading.Thread(target=beat, name='reservation-heartbeat', daemon=True)
    outcome = 'failed'
    try:
        worker.start()
        receipt=dict(result)
        yield receipt
        outcome = receipt.get('outcome','completed')
        if outcome not in TERMINAL:outcome='failed'
    except (KeyboardInterrupt,SystemExit):
        outcome='stopped'
        raise
    finally:
        stop.set()
        if worker.ident is not None:
            worker.join()
        # Body has ended. Completion checks ownership again atomically. A failed
        # heartbeat is surfaced after cleanup, never treated as success.
        complete(run_id, token, "failed" if errors else outcome, work_stopped=True, db=db)
        if errors:
            raise RuntimeError('Reservation heartbeat failed during work') from errors[0]

def process_identity(pid):
    """Windows identity and liveness. Access denied/other errors are unknown, never dead."""
    if os.name!='nt' or type(pid) is not int or pid<=0:return ('unknown',None)
    from ctypes import wintypes as w
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];k.OpenProcess.restype=w.HANDLE
    k.GetProcessTimes.argtypes=[w.HANDLE]+[ctypes.POINTER(w.FILETIME)]*4;k.GetProcessTimes.restype=w.BOOL
    k.WaitForSingleObject.argtypes=[w.HANDLE,w.DWORD];k.WaitForSingleObject.restype=w.DWORD
    k.CloseHandle.argtypes=[w.HANDLE];k.CloseHandle.restype=w.BOOL
    h=k.OpenProcess(0x00101000,False,pid)
    if not h:return ('dead',None) if ctypes.get_last_error()==87 else ('unknown',None)
    try:
        a,b,d,e=(w.FILETIME() for _ in range(4))
        if not k.GetProcessTimes(h,ctypes.byref(a),ctypes.byref(b),ctypes.byref(d),ctypes.byref(e)):return ('unknown',None)
        birth=str((a.dwHighDateTime<<32)|a.dwLowDateTime)
        state=k.WaitForSingleObject(h,0)
        return ('dead' if state==0 else 'alive' if state==258 else 'unknown',birth)
    finally:k.CloseHandle(h)

def recover_local(run_id,*,db=c.DB):
    """Only internal pure in-process work, with recorded OS identity and no workers."""
    _id(run_id)
    with c.transaction(db) as conn:
        _table(conn);row=_row(conn,run_id)
        if row['state']!='active':return {**_public(conn,row,time.time()),'recovered':False}
        if row['mode']!='local_pure' or not row['birth'] or not _owns(conn,row):
            return {**_public(conn,row,time.time()),'recovered':False,'reason':'manual_reconciliation_required'}
        if conn.execute('SELECT 1 FROM reservation_workers WHERE run_id=?',(run_id,)).fetchone():
            return {**_public(conn,row,time.time()),'recovered':False,'reason':'worker_evidence_required'}
        state,birth=process_identity(row['pid'])
        if not (state=='dead' or (state=='alive' and birth and birth!=row['birth'])):
            return {**_public(conn,row,time.time()),'recovered':False,'reason':'process_alive_or_unknown'}
        c.delete_owned(conn,row['token'],row['owner'])
        conn.execute("UPDATE reservation_runs SET state='stopped',updated=? WHERE run_id=?",(time.time(),run_id))
        return {**_public(conn,_row(conn,run_id),time.time()),'recovered':True,'evidence':'recorded_process_exit_or_pid_reuse'}

def provider_id(value):
    if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9%:._-]{1,512}',value):raise ValueError('Invalid provider identity')
    return value

def worker_begin(run_id,reservation_id,worker_id,*,provider='caller',thread_id=None,provider_run_id=None,db=c.DB):
    """Register before dispatch. A second call may bind exact observed T3 IDs, never launch twice."""
    _id(run_id);_id(reservation_id);_id(worker_id)
    if provider not in ('caller','t3'):raise ValueError('Unknown worker provider')
    binding=thread_id is not None or provider_run_id is not None
    if binding:
        if provider!='t3':raise ValueError('Provider identity only for T3')
        provider_id(thread_id);provider_id(provider_run_id)
    with c.transaction(db) as conn:
        _table(conn);row=_authorized(conn,run_id,reservation_id)
        if row['state']!='active' or row['mode']!='external' or not _owns(conn,row):raise RuntimeError('External active owned run required')
        old=conn.execute('SELECT * FROM reservation_workers WHERE run_id=? AND worker_id=?',(run_id,worker_id)).fetchone()
        if old:
            if old['provider']!=provider:raise ValueError('Worker provider already bound')
            if binding:
                if old['state']!='active':raise ValueError('Terminal worker cannot change identity')
                if old['thread_id'] is not None and (old['thread_id'],old['provider_run_id'])!=(thread_id,provider_run_id):raise ValueError('Worker identity already bound')
                conn.execute('UPDATE reservation_workers SET thread_id=?,provider_run_id=?,updated=? WHERE run_id=? AND worker_id=?',(thread_id,provider_run_id,time.time(),run_id,worker_id))
            return {'worker_id':worker_id,'state':old['state'],'launch_allowed':False,'identity_bound':binding or old['thread_id'] is not None}
        if binding:raise ValueError('Register worker before binding provider identities')
        conn.execute('INSERT INTO reservation_workers(run_id,worker_id,state,updated,provider) VALUES(?,?,?,?,?)',(run_id,worker_id,'active',time.time(),provider))
        return {'worker_id':worker_id,'state':'active','launch_allowed':True,'identity_bound':False}

def worker_complete(run_id,reservation_id,worker_id,outcome,*,work_stopped,evidence=None,db=c.DB):
    _id(run_id);_id(reservation_id);_id(worker_id)
    if outcome not in TERMINAL or work_stopped is not True:raise ValueError('Confirmed terminal worker required')
    with c.transaction(db) as conn:
        _table(conn);row=_authorized(conn,run_id,reservation_id)
        old=conn.execute('SELECT * FROM reservation_workers WHERE run_id=? AND worker_id=?',(run_id,worker_id)).fetchone()
        if not old:raise ValueError('Unknown worker')
        if old['provider']=='t3':
            keys={'thread_id','provider_run_id','status','active_run_id','pending_requests','pending_background_tasks'}
            statuses={'completed':'completed','failed':'failed','interrupted':'stopped','cancelled':'stopped','rolled_back':'stopped'}
            if not isinstance(evidence,dict) or set(evidence)!=keys or not old['thread_id'] or evidence['thread_id']!=old['thread_id'] or evidence['provider_run_id']!=old['provider_run_id'] or statuses.get(evidence['status'])!=outcome or evidence['active_run_id'] is not None or type(evidence['pending_requests']) is not int or evidence['pending_requests']!=0 or type(evidence['pending_background_tasks']) is not int or evidence['pending_background_tasks']!=0:
                raise ValueError('Matching T3 terminal receipt and zero active/pending work required')
        elif evidence is not None:raise ValueError('Unexpected provider evidence')
        encoded=json.dumps(evidence,sort_keys=True) if evidence is not None else None
        if old['state']==outcome and old['terminal_evidence']==encoded:return {'worker_id':worker_id,'state':outcome,'duplicate':True}
        if old['state']!='active' or row['state']!='active' or not _owns(conn,row):raise RuntimeError('Worker state or ownership changed')
        conn.execute('UPDATE reservation_workers SET state=?,updated=?,terminal_evidence=? WHERE run_id=? AND worker_id=?',(outcome,time.time(),encoded,run_id,worker_id))
        return {'worker_id':worker_id,'state':outcome,'duplicate':False,'receipt_authentication':'connector caller report; not independently authenticated locally'}

def list_runs(limit=30,*,db=c.DB):
    if type(limit) is not int or not 1<=limit<=100:raise ValueError('Invalid limit')
    with c.transaction(db) as conn:
        _table(conn)
        return [_public(conn,row,time.time()) for row in conn.execute("SELECT * FROM reservation_runs ORDER BY CASE WHEN state='active' THEN 0 WHEN state='waiting' THEN 1 ELSE 2 END,updated DESC LIMIT ?",(limit,))]

def recover_pure_conflicts(resources,*,db=c.DB):
    resources=c.validate_resources(resources)
    with c.transaction(db) as conn:
        _table(conn)
        ids=[row['run_id'] for row in conn.execute("SELECT * FROM reservation_runs WHERE state='active' AND mode='local_pure'") if set(c.exclusive(json.loads(row['resources'])))&set(c.exclusive(resources))]
    return [recover_local(i,db=db) for i in ids]
