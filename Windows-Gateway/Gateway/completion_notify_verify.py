"""One-shot limited-user offline notification verification."""

import asyncio,hashlib,json,os,subprocess,sys,unittest

from pathlib import Path

from datetime import datetime,timezone
import ctypes
from ctypes import wintypes

from unittest.mock import patch

from fastmcp import Client

from fastmcp.client.transports import StdioTransport

import completion_notify_test

import completion_notify as n

from gateway_v11 import mcp

ROOT=Path(__file__).resolve().parent.parent

if os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin():raise SystemExit("Limited user required")
if sys.argv[1:]==[]:
    p=subprocess.run([str(Path(sys.executable).with_name("python.exe")),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=100)
    (ROOT/"Logs"/"completion-notify-worker.log").write_text(p.stderr.decode("utf-8",errors="replace")[-4000:],encoding="utf-8")
    raise SystemExit(p.returncode)
if sys.argv[1:]!=["--worker"]:raise SystemExit(2)
receipt={"utc":datetime.now(timezone.utc).isoformat(),"ok":False,"network_mail_sent":False}

async def check():

    import uuid

    p=Path(__file__).with_name("gateway_v11.py")

    python=Path(sys.executable).with_name("python.exe")

    async with Client(StdioTransport(command=str(python),args=[str(p)]),timeout=25) as c:

        tools=await c.list_tools()

        assert len(tools)==57,len(tools)

        t=next(t for t in tools if t.name=="notify_completion")

        assert set(t.inputSchema["properties"])=={"project","run_id","status"},t.inputSchema

        receipt["tool_schema"]=t.inputSchema

    with patch.object(n,"notify",return_value={"offline":True}) as fake:

        async with Client(mcp,timeout=15) as c:

            args={"project":"BRAIN","run_id":uuid.uuid4().hex,"status":"completed"}

            await c.call_tool("notify_completion",args)

            assert fake.call_count==1

            try:await c.call_tool("notify_completion",{**args,"recipient":"not-allowed@example.invalid"})

            except Exception:pass

            assert fake.call_count==1,"unexpected recipient field accepted"

    receipt["mcp_tools"]=57

    receipt["unknown_fields_rejected"]=True

try:

    suite=unittest.defaultTestLoader.loadTestsFromModule(completion_notify_test)

    import io

    out=io.StringIO()

    r=unittest.TextTestRunner(stream=out,verbosity=2).run(suite)

    receipt.update(tests=r.testsRun,details=out.getvalue(),unit_ok=r.wasSuccessful())

    assert r.wasSuccessful()

    asyncio.run(check())

    receipt["sender_configured"]=n.configuration() is not None

    receipt["source_hashes"]={f:hashlib.sha256((ROOT/"Gateway"/f).read_bytes()).hexdigest() for f in ("completion_notify.py","completion_notify_test.py","gateway_v11.py","completion_notify_verify.py")}

    receipt["ok"]=True

except BaseException as e:receipt["error"]=type(e).__name__+": "+str(e)

finally:

    (ROOT/"Logs"/"completion-notify-verify.json").write_text(json.dumps(receipt,ensure_ascii=True,indent=2),encoding="utf-8")

sys.exit(0 if receipt["ok"] else 1)
