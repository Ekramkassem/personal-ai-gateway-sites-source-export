"""Shared admission and Scheduler contract for the two independent V8 ledgers."""
import hashlib
import json
import time
from pathlib import Path

import code_collaboration as c
import owner_policy as policy
from reliable_execution import exclusive, utc


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS approval_context(id TEXT PRIMARY KEY, ticket TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS queue_state_time ON jobs(state,updated,id)")


def expire(db, seconds):
    db.execute("""UPDATE jobs SET state='cancelled',result=?,updated=? WHERE state='accepted'
                  AND (julianday(updated) IS NULL OR julianday(updated)<=julianday('now')-?/86400.0)""",
               (json.dumps(dict(reason="ApprovalRequestExpired", executed=False)), utc(), seconds))


def submit(ledger, job, digest, insert, values):
    with ledger.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        expire(db, ledger.ttl)
        old = db.execute("SELECT digest FROM jobs WHERE id=?", (job,)).fetchone()
        if old:
            if old[0] != digest:
                raise ValueError("Conflicting job identity")
        else:
            if db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('accepted','running')").fetchone()[0] >= 32:
                raise ValueError("Queue full")
            db.execute(insert, (*values, utc()))
            db.execute("INSERT INTO approval_context VALUES(?,?)", (job, policy.ticket()))
    receipt = ledger.status(job)
    if not old and receipt["state"] == "accepted":
        try:
            receipt["wake"] = ledger.wake(job)
        except Exception as exc:
            receipt["wake"] = dict(start_requested=None, error=type(exc).__name__, recovery="kick")
    return receipt


def context(ledger, job):
    with ledger.connect() as db:
        row = db.execute("SELECT ticket FROM approval_context WHERE id=?", (job,)).fetchone()
    return row[0] if row else None


def drain(ledger, handler, limit=32):
    last = None
    with exclusive(ledger.base / ledger.lock, ledger.base):
        start = time.monotonic()
        ledger.recover()
        for _ in range(min(limit, 32)):
            if time.monotonic() - start >= 30:
                break
            row = ledger.claim()
            if not row:
                break
            ledger.process(row, handler)
            last = ledger.status(row["id"])
        with ledger.connect() as db:
            pending = db.execute("SELECT id FROM jobs WHERE state='accepted' LIMIT 1").fetchone()
    if pending:
        ledger.wake(pending[0])
    return last


def verify_sources(script, pin, python):
    folder = script.parent
    manifest = json.loads(c.safe(pin, True, True).read_text(encoding="ascii"))
    files = [script, folder/"owner_policy.py", folder/"execution_queue.py",
             folder/"remote_probe_agent_v8_gemini_candidate.py", folder/"reliable_execution.py",
             folder/"code_collaboration.py", folder/"remote_unified_operations_v8_gemini_candidate.py", python]
    if script.name == "remote_desktop_jobs_candidate.py":
        files.extend([folder/"desktop_actions.py", folder/"approved_desktop.py",
                      folder/"cua_desktop_adapter.py",
                      folder/"coordination.py", folder/"local_tasks.py", folder/"workflow.py",
                      Path.home()/"AppData/Local/BRAIN-MCP/toolkit/python/Scripts/python.exe"])
    for file in files:
        if hashlib.sha256(c.safe(file, True, True).read_bytes()).hexdigest() != manifest[file.name]:
            raise PermissionError("Worker source pin mismatch: " + file.name)


def checked_task(task, python, root, script, pin):
    import win32com.client
    policy.require_owner()
    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    t = service.GetFolder("\\").GetTask(task)
    return validate_task(t, python, root, script, pin)


def validate_task(t, python, root, script, pin):
    import win32security as sec
    d = t.Definition
    p = d.Principal
    user = str(p.UserId)
    sid = user if user.startswith("S-1-") else sec.ConvertSidToStringSid(sec.LookupAccountName(None, user)[0])
    # TASK_INSTANCES_QUEUE ensures a Run while exiting survives the last empty SELECT.
    if (sid != policy.OWNER or p.LogonType != 3 or p.RunLevel != 0 or d.Actions.Count != 1
            or d.Triggers.Count or d.Settings.MultipleInstances != 1 or not t.Enabled or t.State not in (2,3,4)):
        raise PermissionError("Limited queued owner task required")
    a = d.Actions.Item(1)
    if (a.Type != 0 or Path(a.Path) != python or a.Arguments != f'"{script}"'
            or Path(a.WorkingDirectory) != root):
        raise PermissionError("Unexpected task action")
    verify_sources(script, pin, python)
    return t


def signal(ledger, job, checked):
    import pythoncom
    pythoncom.CoInitialize()
    try:
        state = ledger.status(job)["state"]
        if state not in ("accepted", "running"):
            return dict(state=state, start_requested=False)
        task = checked()
        task.Run("")
        return dict(state=state, start_requested=True, reconcile_only=state == "running")
    finally:
        pythoncom.CoUninitialize()
