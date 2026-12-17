"""Fixed browser worker in a Windows Job Object, not an arbitrary execution API."""
import json,os,subprocess,sys,tempfile,time,uuid,msvcrt
from pathlib import Path
import win32job,win32process,win32event,win32api,win32con
ROOT=Path(__file__).resolve().parent
NODE=Path(r"C:\Program Files\nodejs\node.exe")
MAX_INPUT=65536
MAX_OUTPUT=262144

def run(raw,fixture=False):
    if len(raw)>MAX_INPUT:raise ValueError("Input too large")
    job=win32job.CreateJobObject(None,"Local\\AIWorkspace-browser-"+uuid.uuid4().hex)
    process=thread=None
    with tempfile.TemporaryFile() as stdin,tempfile.TemporaryFile() as stdout,tempfile.TemporaryFile() as stderr:
        try:
            info=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
            limits=info["BasicLimitInformation"]
            limits["LimitFlags"]=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE|win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS|win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
            limits["ActiveProcessLimit"]=16
            info["JobMemoryLimit"]=1024*1024*1024
            win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,info)
            stdin.write(raw);stdin.seek(0)
            handles=[msvcrt.get_osfhandle(f.fileno()) for f in (stdin,stdout,stderr)]
            for h in handles:os.set_handle_inheritable(h,True)
            si=win32process.STARTUPINFO()
            si.dwFlags|=win32con.STARTF_USESTDHANDLES
            si.hStdInput,si.hStdOutput,si.hStdError=handles
            args=[str(NODE),str(ROOT/"browser_session.cjs")]
            if fixture:
                # Fixed synthetic test: child must be terminated with its parent.
                args=[str(NODE),"-e","require('node:child_process').spawn(process.execPath,['-e','setTimeout(()=>{},30000)'],{stdio:'ignore'});setTimeout(()=>{},30000)"]
            try:
                process,thread,_,_=win32process.CreateProcess(str(NODE),subprocess.list2cmdline(args),None,None,True,win32con.CREATE_SUSPENDED|win32con.CREATE_NO_WINDOW,None,str(ROOT),si)
            finally:
                for h in handles:os.set_handle_inheritable(h,False)
            try:win32job.AssignProcessToJobObject(job,process)
            except Exception:
                win32process.TerminateProcess(process,1)
                raise
            win32process.ResumeThread(thread)
            def active():return win32job.QueryInformationJobObject(job,win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]
            if fixture:
                deadline=time.monotonic()+5
                while active()!=2 and time.monotonic()<deadline:time.sleep(.05)
                observed=active()
                if observed!=2:raise RuntimeError("Synthetic child not observed")
                win32job.TerminateJobObject(job,0)
                deadline=time.monotonic()+5
                while active() and time.monotonic()<deadline:time.sleep(.05)
                if active():raise RuntimeError("Child process remains")
                return {"ok":True,"observed_processes":observed,"remaining_processes":active(),"job_limit_mib":1024,"process_limit":16}
            wait=win32event.WaitForSingleObject(process,55000)
            if wait!=win32event.WAIT_OBJECT_0:
                win32job.TerminateJobObject(job,1)
                return {"ok":False,"error":"browser_timeout"}
            code=win32process.GetExitCodeProcess(process)
            # Clean up any descendants before returning, even on success.
            win32job.TerminateJobObject(job,0)
            deadline=time.monotonic()+3
            while active() and time.monotonic()<deadline:time.sleep(.05)
            if active():raise RuntimeError("Browser process cleanup incomplete")
            stdout.seek(0);data=stdout.read(MAX_OUTPUT+1)
            if len(data)>MAX_OUTPUT:raise RuntimeError("Browser receipt exceeds limit")
            try:r=json.loads(data.decode("utf-8").strip().splitlines()[-1])
            except (ValueError,IndexError):return {"ok":False,"error":"browser_receipt_unavailable","exit":code}
            if not isinstance(r,dict) or code and r.get("ok") is not False:raise RuntimeError("Invalid browser receipt")
            r["process_guard"]={"remaining_processes":0,"job_limit_mib":1024,"process_limit":16}
            return r
        finally:
            win32api.CloseHandle(job)
            if thread:win32api.CloseHandle(thread)
            if process:win32api.CloseHandle(process)

if __name__=="__main__":
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():raise RuntimeError("Limited user required")
        if sys.argv[1:]==["--self-test"]:result=run(b"",True)
        elif not sys.argv[1:]:result=run(sys.stdin.buffer.read(MAX_INPUT+1))
        else:raise ValueError("Invalid arguments")
        print(json.dumps(result,ensure_ascii=True))
    except Exception as e:
        print(json.dumps({"ok":False,"error":"browser_guard_failed","type":type(e).__name__,"message":str(e)[:240]}))
        raise SystemExit(1)
