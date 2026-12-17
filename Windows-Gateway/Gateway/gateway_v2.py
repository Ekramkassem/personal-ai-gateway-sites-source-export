"""BRAIN local gateway v0.2 candidate; stdio only."""
import asyncio, json, sys
from fastmcp import Client
from gateway import mcp, audit
import workflow as w

@mcp.tool
def project_status() -> dict:
    """Read current commit and cleanliness; no source file contents or Git writes."""
    return w.snapshot()

@mcp.tool
def resource_status() -> dict:
    """Read available RAM and disk; show minimum resource gate."""
    return w.resources()

@mcp.tool
def route_workload(kind: str) -> dict:
    """Recommend a fixed tool route; never dispatch paid or subscription models."""
    return w.route(kind)

@mcp.tool
def test_history(limit: int = 10) -> dict:
    """Retrieve persisted test checkpoints. No raw logs or secrets."""
    return {"runs": w.history(limit)}

@mcp.tool
async def run_local_tests(profile: str) -> dict:
    """Run fixed CVD or mocked router regression checks; record commit and counts."""
    result = await asyncio.to_thread(w.run_profile, profile)
    audit("local_tests:" + profile, result["passed"])
    return result

@mcp.tool
def resume_context() -> dict:
    """Return the current Git checkpoint and recent test evidence, without source or secrets."""
    snapshot=w.snapshot()
    latest_by_profile,active=w.latest_runs()
    profiles={}
    for profile in w.PROFILES:
        latest=latest_by_profile.get(profile)
        current=bool(latest and latest["head"]==snapshot["head"])
        result=(latest or {}).get("result") or {}
        counts=result.get("counts",{})
        usable=bool(latest and latest["state"]=="passed" and current
                    and snapshot["tracked_clean"] and snapshot["head"]==w.REVIEWED_HEAD
                    and result.get("passed") is True and counts.get("tests")==w.EXPECTED[profile]
                    and counts.get("pass")==w.EXPECTED[profile]
                    and all(counts.get(k)==0 for k in ("fail","skipped","cancelled","todo")))
        profiles[profile]={"state":latest["state"] if latest else "not_run",
                           "current_head":current,"usable":usable,
                           "run_id":latest["id"] if latest else None}
    return {"gateway_version":"0.2","project":snapshot,"test_evidence":profiles,
            "active_or_interrupted_runs":active,
            "baseline_evidence_usable":not active and all(p["usable"] for p in profiles.values()),
            "review_required":True,"automatic_commit":False}

@mcp.tool
async def security_gate() -> dict:
    """Run offline Semgrep and redacted Gitleaks checks on gateway sources only."""
    import security_check
    result=await asyncio.to_thread(security_check.scan)
    audit("security_gate",result["passed"])
    return result

async def self_test():
    async with Client(mcp, timeout=100) as client:
        names={t.name for t in await client.list_tools()}
        assert names=={"inventory","discover","duckdb_smoke","serena_symbols","project_status","resource_status","route_workload","test_history","run_local_tests","resume_context","security_gate"}, names
        for name,args in [("project_status",{}),("resource_status",{}),("route_workload",{"kind":"complex_review"}),("test_history",{})]:
            r=await client.call_tool(name,args)
            print(name,r.content[0].text,flush=True)
        for name,args in [("route_workload",{"kind":"arbitrary"}),("run_local_tests",{"profile":"arbitrary"}),("test_history",{"limit":1000})]:
            try:
                await client.call_tool(name,args)
            except Exception:
                print("Rejected:",name,flush=True)
            else:
                raise AssertionError("Unexpected acceptance: "+name)
        for profile in ("cvd","router_mock"):
            r=await client.call_tool("run_local_tests",{"profile":profile})
            data=json.loads(r.content[0].text)
            print("test",profile,json.dumps(data),flush=True)
            assert data["passed"], data
        assert w.history(2)[0]["state"]=="passed"
        r=await client.call_tool("security_gate",{})
        data=json.loads(r.content[0].text)
        print("security_gate",json.dumps(data),flush=True)
        assert data["passed"], data
        r=await client.call_tool("resume_context",{})
        data=json.loads(r.content[0].text)
        print("resume_context",json.dumps(data),flush=True)
        assert data["baseline_evidence_usable"],data
        print("GATEWAY V2 SELF-TEST PASS",flush=True)

if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:
        asyncio.run(self_test())
    elif not sys.argv[1:]:
        mcp.run(transport="stdio")
    else:
        raise SystemExit("Usage: gateway_v2.py [--self-test]")
