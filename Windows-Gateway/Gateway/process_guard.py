"""Windows Job Object isolation proof for a fixed synthetic parent/child process."""
import json, subprocess, sys, time, uuid
import win32job, win32process, win32event, win32api, win32con

def smoke():
    job=win32job.CreateJobObject(None,'Local\\AIWorkspace-'+uuid.uuid4().hex)
    process=thread=None
    try:
        info=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
        limits=info["BasicLimitInformation"]
        limits["LimitFlags"]=(win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE|win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS|win32job.JOB_OBJECT_LIMIT_JOB_MEMORY)
        limits["ActiveProcessLimit"]=2
        info["JobMemoryLimit"]=256*1024*1024
        win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,info)
        payload="import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); time.sleep(20)"
        exe=sys._base_executable
        process,thread,pid,tid=win32process.CreateProcess(exe,subprocess.list2cmdline([exe,"-c",payload]),None,None,False,win32con.CREATE_SUSPENDED|win32con.CREATE_NO_WINDOW,None,None,win32process.STARTUPINFO())
        # Fail closed: no execution until the process is successfully confined to the job.
        try: win32job.AssignProcessToJobObject(job,process)
        except Exception:
            win32process.TerminateProcess(process,1)
            raise
        win32process.ResumeThread(thread)
        def active():
            return win32job.QueryInformationJobObject(job,win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]
        deadline=time.monotonic()+6
        while active()!=2 and time.monotonic()<deadline: time.sleep(.05)
        count=active()
        if count!=2: raise RuntimeError("Synthetic child process not observed")
        win32job.TerminateJobObject(job,0)
        if win32event.WaitForSingleObject(process,5000)!=win32event.WAIT_OBJECT_0: raise RuntimeError("Parent did not exit")
        deadline=time.monotonic()+5
        while active()!=0 and time.monotonic()<deadline: time.sleep(.05)
        if active()!=0: raise RuntimeError("Child process still active")
        return {"passed":True,"observed_processes":count,"remaining_processes":active(),"job_memory_limit_mib":256,"active_process_limit":2,"scope":"process-tree limits only; not filesystem or network isolation"}
    finally:
        win32api.CloseHandle(job)
        if thread: win32api.CloseHandle(thread)
        if process: win32api.CloseHandle(process)
if __name__=="__main__":print(json.dumps(smoke()))
