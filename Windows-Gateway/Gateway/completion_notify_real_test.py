"""One fixed real-mail test, only with user-provisioned Credential Manager entry."""
import ctypes,json,os,sqlite3,sys
from pathlib import Path
from datetime import datetime,timezone
import completion_notify as n
from notify_credential import SENDER

ROOT=Path(__file__).resolve().parent.parent
RUN_ID="16a9be5706374a1b81e7aa93f3a8d412"
def main():
    if os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin():
        return 2
    r={"utc":datetime.now(timezone.utc).isoformat(),"sender":SENDER,"run_id":RUN_ID,"real_mail_test":True}
    try:
        cfg=n.configuration()
        if not cfg:
            r.update(ok=False,mail_status="not_attempted",reason="sender_not_configured")
        else:
            n.notify("GATEWAY",RUN_ID,"completed",config=lambda:cfg,start=lambda worker:worker())
            with n.transaction(n.DB) as c:
                row=c.execute("SELECT * FROM completion_notifications WHERE run_id=?",(RUN_ID,)).fetchone()
                r.update(ok=row["mail_status"]=="accepted",mail_status=row["mail_status"],reason=row["reason"],automatic_retry=False)
    except Exception as e:
        r.update(ok=False,mail_status="not_confirmed",reason=type(e).__name__)
    target=ROOT/"Logs"/"completion-notify-real-test.json"
    tmp=target.with_suffix(".tmp")
    tmp.write_text(json.dumps(r,ensure_ascii=True,indent=2),encoding="utf-8")
    tmp.replace(target)
    return 0 if r["ok"] else 1
if __name__=="__main__":raise SystemExit(main())
