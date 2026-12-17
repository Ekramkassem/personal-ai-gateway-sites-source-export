"""Bounded offline browser fixture tool, using installed Playwright/Chrome."""
import asyncio,json,subprocess,os
from pathlib import Path
import coordination as coord
import local_tasks as jobs
import workflow as w
ROOT=Path(__file__).resolve().parent
NODE=Path(r"C:\Program Files\nodejs\node.exe")
async def run_browser(plan):
    raw=json.dumps(plan,ensure_ascii=True,allow_nan=False)
    if len(raw)>65536:raise ValueError("Browser plan too large")
    def work():
        with coord.reserved(["heavy-work"],"browser-fixture"),jobs.worker_lock():
            available=w.resources()
            if not available["test_resources_ok"]:
                return {"ok":False,"error":"disk_floor","minimum_disk_gib":2}
            python=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/python/Scripts/python.exe"
            p=subprocess.run([str(python),str(ROOT/"browser_process_guard.py")],input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf-8",env=w.env(),timeout=70,shell=False,creationflags=subprocess.CREATE_NO_WINDOW)
            try:return json.loads(p.stdout.strip().splitlines()[-1])
            except (ValueError,IndexError):return {"ok":False,"error":"browser_receipt_unavailable","exit":p.returncode}
    try:return await asyncio.to_thread(work)
    except coord.ResourceBusy as e:return {"ok":False,"error":"resource_busy","conflicts":e.conflicts}
