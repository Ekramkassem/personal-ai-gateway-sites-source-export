"""Cooperative cross-chat reservations; not an authorization or filesystem sandbox."""
import argparse, json, os, re, secrets, sqlite3, time
from contextlib import contextmanager
from pathlib import Path

DB=Path(__file__).resolve().parent.parent/"Memory"/"coordination.sqlite3"
RESOURCES=frozenset(("gateway-write","brain-write","desktop","heavy-work","handoff-write"))
STALE_AFTER=1800
FORCE_LIFECYCLE=False

def lifecycle_enabled():
    if FORCE_LIFECYCLE or os.environ.get('GATEWAY_LIFECYCLE_VERIFY')=='1':return True
    try:
        return json.loads((Path(__file__).resolve().parent.parent/'Config/workspace.json').read_text(encoding='utf-8-sig')).get('canonical')=='Gateway/gateway_v12.py'
    except (OSError,ValueError):return False

@contextmanager
def transaction(db=DB):
    c=sqlite3.connect(db,timeout=5,isolation_level=None)
    c.row_factory=sqlite3.Row
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("CREATE TABLE IF NOT EXISTS reservations(resource TEXT PRIMARY KEY,owner TEXT NOT NULL,token TEXT NOT NULL,updated REAL NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS shared_compute(token TEXT PRIMARY KEY,owner TEXT NOT NULL,updated REAL NOT NULL)")
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:c.close()

def validate_resources(resources):
    if not isinstance(resources,(tuple,list)) or not resources or any(r not in RESOURCES for r in resources) or len(set(resources))!=len(resources):
        raise ValueError("Select unique known resources")
    return sorted(resources)

def exclusive(resources):
    return [r for r in resources if r!="heavy-work"]

def owned_rows(conn,token):
    # Legacy active heavy-work rows remain valid until their actual owner completes.
    rows=list(conn.execute("SELECT resource,owner FROM reservations WHERE token=?",(token,)))
    rows+=list(conn.execute("SELECT 'heavy-work' AS resource,owner FROM shared_compute WHERE token=?",(token,)))
    return sorted(rows,key=lambda r:r["resource"])

def insert_owned(conn,resources,owner,token,now):
    conn.executemany("INSERT INTO reservations VALUES(?,?,?,?)",[(r,owner,token,now) for r in exclusive(resources)])
    if "heavy-work" in resources:conn.execute("INSERT INTO shared_compute VALUES(?,?,?)",(token,owner,now))

def renew_owned(conn,token,now):
    conn.execute("UPDATE reservations SET updated=? WHERE token=?",(now,token))
    conn.execute("UPDATE shared_compute SET updated=? WHERE token=?",(now,token))

def delete_owned(conn,token,owner=None):
    if owner is None:
        conn.execute("DELETE FROM reservations WHERE token=?",(token,))
        conn.execute("DELETE FROM shared_compute WHERE token=?",(token,))
    else:
        conn.execute("DELETE FROM reservations WHERE token=? AND owner=?",(token,owner))
        conn.execute("DELETE FROM shared_compute WHERE token=? AND owner=?",(token,owner))

def public(r,now):
    return {"resource":r["resource"],"owner":r["owner"],"age_seconds":max(0,round(now-r["updated"])),"review_stale":now-r["updated"]>STALE_AFTER}

def claim(owner,resources,db=DB):
    if not isinstance(owner,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",owner):raise ValueError("Invalid owner label")
    resources=validate_resources(resources)
    with transaction(db) as c:
        now=time.time()
        occupied=[public(r,now) for r in c.execute("SELECT * FROM reservations ORDER BY resource") if r["resource"] in exclusive(resources)]
        if occupied:return {"acquired":False,"conflicts":occupied}
        token=secrets.token_hex(16)
        insert_owned(c,resources,owner,token,now)
        return {"acquired":True,"owner":owner,"resources":resources,"reservation_id":token}

def status(db=DB):
    with transaction(db) as c:return [public(r,time.time()) for r in c.execute("SELECT * FROM reservations WHERE resource!='heavy-work' ORDER BY resource")]

def finish(token,renew=False,db=DB):
    if not isinstance(token,str) or not re.fullmatch("[0-9a-f]{32}",token):raise ValueError("Invalid reservation ID")
    with transaction(db) as c:
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reservation_runs'").fetchone() and c.execute("SELECT 1 FROM reservation_runs WHERE token=?",(token,)).fetchone():raise ValueError("Managed reservation requires lifecycle heartbeat or completion")
        rows=owned_rows(c,token)
        if not rows:raise ValueError("Unknown reservation ID")
        if renew:renew_owned(c,token,time.time())
        else:delete_owned(c,token)
        return {"renewed" if renew else "released":True,"resources":[r[0] for r in rows]}

class ResourceBusy(RuntimeError):
    def __init__(self,conflicts):
        self.conflicts=conflicts
        super().__init__("Resources busy: "+", ".join(r["resource"] for r in conflicts))

@contextmanager
def reserved(resources,operation,db=DB,*,task_id=None,pure=False):
    """Heartbeat and journal actual bounded work, never infer detached workers stopped."""
    owner=f"{operation}-{secrets.token_hex(6)}"
    if not lifecycle_enabled():
        result=claim(owner,resources,db=db)
        if not result['acquired']:raise ResourceBusy(result['conflicts'])
        try:yield result
        finally:finish(result['reservation_id'],db=db)
        return
    import reservation_lifecycle as lifecycle
    with lifecycle.managed(secrets.token_hex(16),owner,resources,db=db,task_id=task_id,pure=pure) as receipt:
        yield receipt

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation",choices=("status","claim","renew","release"))
    p.add_argument("--owner")
    p.add_argument("--resources",nargs="+")
    p.add_argument("--reservation-id")
    a=p.parse_args()
    if a.operation=="status":r={"reservations":status()}
    elif a.operation=="claim":r=claim(a.owner,a.resources)
    else:r=finish(a.reservation_id,a.operation=="renew")
    print(json.dumps(r,ensure_ascii=True))
if __name__=="__main__":main()
