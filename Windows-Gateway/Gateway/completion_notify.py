"""Fixed status-only completion mail; no task dispatch, no automatic retry."""



import os, re, ssl, smtplib, sqlite3, threading, time



from contextlib import contextmanager



from datetime import datetime, timezone



from email.message import EmailMessage



from pathlib import Path







DB=Path(__file__).resolve().parent.parent/"Memory"/"plans.sqlite3"



RECIPIENT="9o1ms4@mail.instinct.com"



SUBJECTS={"BRAIN":"check chatgpt and respond to it | BRAIN","GATEWAY":"check chatgpt and respond to it | Gateway"}



LABELS={"BRAIN":"BRAIN","GATEWAY":"Gateway"}



STATUSES={"completed":"\u062a\u0645","failed":"\u0641\u0634\u0644","stopped":"\u0645\u062a\u0648\u0642\u0641"}



DELAY=10







def now():return datetime.now(timezone.utc).isoformat(timespec="seconds")



def validate(project,run_id,status):



    if project not in SUBJECTS or status not in STATUSES:raise ValueError("Invalid project or terminal status")



    if not isinstance(run_id,str) or not re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}",run_id):raise ValueError("Stable UUID4 hex run ID required")







@contextmanager



def transaction(db):



    c=sqlite3.connect(db,timeout=5,isolation_level=None)



    c.row_factory=sqlite3.Row



    try:



        c.execute("BEGIN IMMEDIATE")



        c.execute("CREATE TABLE IF NOT EXISTS completion_notifications(run_id TEXT PRIMARY KEY,project TEXT NOT NULL,task_status TEXT NOT NULL,created TEXT NOT NULL,mail_status TEXT NOT NULL,updated TEXT NOT NULL,reason TEXT)")



        yield c



        c.commit()



    except BaseException:



        c.rollback();raise



    finally:c.close()







def result(row,duplicate=False):



    r=dict(row)



    r["duplicate"]=duplicate



    r["automatic_retry"]=False



    r["final_response_confirmed"]=False



    return r







def configuration():
    from notify_credential import configuration as local_configuration
    return local_configuration()

def message(project,run_id,status,stamp,sender):



    validate(project,run_id,status)



    m=EmailMessage()



    m["From"]=sender;m["To"]=RECIPIENT;m["Subject"]=SUBJECTS[project]



    m.set_content(f"Project: {LABELS[project]}\nRun: {run_id}\nStatus: {STATUSES[status]}\nTime: {stamp}\n")



    return m







def smtp_send(cfg,msg):



    # Distinguish an explicit rejection from loss of the reply after submission.



    client=None



    submitted=False



    try:



        client=smtplib.SMTP_SSL(cfg["HOST"],465,timeout=15,context=ssl.create_default_context())



        client.login(cfg["USERNAME"],cfg["PASSWORD"])



        submitted=True



        refused=client.send_message(msg,from_addr=cfg["SENDER"],to_addrs=[RECIPIENT])



        return ("failed","recipient_rejected") if refused else ("accepted",None)



    except (smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPDataError,smtplib.SMTPAuthenticationError):



        return "failed","smtp_rejected"



    except Exception:



        return ("uncertain","transport_interrupted") if submitted else ("failed","connection_or_authentication_failed")



    finally:



        if client is not None:



            try:client.close()



            except Exception:pass







def finish(db,run_id,cfg,send,sleep):



    try:sleep(DELAY)



    except BaseException:return



    with transaction(db) as c:



        row=c.execute("SELECT * FROM completion_notifications WHERE run_id=?",(run_id,)).fetchone()



        if row is None or row["mail_status"]!="queued":return



        # Commit unknown before making the one network attempt. A crash is never retried.



        c.execute("UPDATE completion_notifications SET mail_status='uncertain',updated=?,reason='attempt_started' WHERE run_id=?",(now(),run_id))



    try:



        mail_status,reason=send(cfg,message(row["project"],run_id,row["task_status"],row["created"],cfg["SENDER"]))



        if (mail_status,reason) not in (("accepted",None),("failed","recipient_rejected"),("failed","smtp_rejected"),("failed","connection_or_authentication_failed"),("uncertain","transport_interrupted")):



            mail_status,reason="uncertain","invalid_transport_result"



    except Exception:mail_status,reason="uncertain","transport_exception"



    with transaction(db) as c:



        c.execute("UPDATE completion_notifications SET mail_status=?,updated=?,reason=? WHERE run_id=? AND mail_status='uncertain' AND reason='attempt_started'",(mail_status,now(),reason,run_id))







def launch(fn):



    threading.Thread(target=fn,daemon=False,name="completion-mail").start()







def notify(project,run_id,status,*,db=DB,config=configuration,send=smtp_send,sleep=time.sleep,start=launch):



    validate(project,run_id,status)



    with transaction(db) as c:



        old=c.execute("SELECT * FROM completion_notifications WHERE run_id=?",(run_id,)).fetchone()



        if old:



            if old["project"]!=project or old["task_status"]!=status:raise ValueError("Run ID already bound")



            # An abandoned queue is not resumed after restart or an unknown worker outcome.

            if old["mail_status"]=="queued" and (datetime.now(timezone.utc)-datetime.fromisoformat(old["created"])).total_seconds()>120:

                c.execute("UPDATE completion_notifications SET mail_status='uncertain',updated=?,reason='queue_outcome_unknown' WHERE run_id=?",(now(),run_id))

                old=c.execute("SELECT * FROM completion_notifications WHERE run_id=?",(run_id,)).fetchone()

            return result(old,True)



        cfg=config()



        stamp=now()



        c.execute("INSERT INTO completion_notifications VALUES(?,?,?,?,?,?,?)",(run_id,project,status,stamp,"queued" if cfg else "failed",stamp,None if cfg else "sender_not_configured"))



        row=c.execute("SELECT * FROM completion_notifications WHERE run_id=?",(run_id,)).fetchone()



    if cfg:



        try:start(lambda:finish(db,run_id,cfg,send,sleep))



        except Exception:



            with transaction(db) as c:



                c.execute("UPDATE completion_notifications SET mail_status='uncertain',updated=?,reason='worker_start_uncertain' WHERE run_id=? AND mail_status='queued'",(now(),run_id))



                row=c.execute("SELECT * FROM completion_notifications WHERE run_id=?",(run_id,)).fetchone()



    return result(row)
