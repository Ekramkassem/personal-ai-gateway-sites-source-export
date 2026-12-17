"""Deterministic workload routing policy. Planning only, no model or shell dispatch."""
import math
POLICY="route-policy-v1"
LOCAL={
    "inspect":("serena_symbols",0,()),
    "data":("duckdb_smoke",0,()),
    "memory":("search_notes",0,()),
    "test":("run_local_tests",1,("heavy-work","brain-write")),
    "browser_fixture":("browser_fixture_run",1.5,("heavy-work",)),
    "desktop":("desktop_run",1,("desktop","heavy-work")),
    "desktop_sequence":("desktop_run_windows",1,("desktop","heavy-work")),
}
MODELS={"audit":("gpt-6-luna","low"),"coding":("gpt-6.1-terra","low"),"complex_review":("gpt-6.3-astra","medium")}
def route(kind,complexity,allow_external,resources,reservations):
    if not isinstance(kind,str) or kind not in set(LOCAL)|set(MODELS):raise ValueError("Unknown workload")
    if complexity not in ("simple","moderate","complex"):raise ValueError("Unknown complexity")
    if type(allow_external) is not bool:raise ValueError("Explicit external preference required")
    ram=resources.get("ram_available_gib")
    disk=resources.get("disk_free_gib")
    if any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in (ram,disk)):raise ValueError("Invalid resource snapshot")
    result={"policy":POLICY,"kind":kind,"complexity":complexity,"automatic_dispatch":False,"external_calls":False,"paid_fallback":False,"snapshot_only":True}
    if kind in LOCAL:
        tool,min_ram,required=LOCAL[kind]
        result.update(route="local",tool=tool,minimum_ram_gib=0,required_resources=list(required),scope="existing bounded tool only")
    else:
        if not allow_external:
            return {**result,"route":"current_chat","state":"ready","reason":"external_model_not_requested"}
        model,effort=MODELS[kind]
        if complexity=="complex":model,effort=MODELS["complex_review"]
        min_ram=1.5;required=("heavy-work",)
        result.update(route="t3",provider="codex",model=model,reasoning_effort=effort,service_tier="default",minimum_ram_gib=0,required_resources=list(required),catalog_snapshot="2026-12-12",requires_live_catalog_check=True,requires_explicit_dispatch=True,usage_verified=False,max_workers=1)
    conflicts=[{"resource":r["resource"],"owner":r["owner"]} for r in reservations if r["resource"] in required and r["resource"]!="heavy-work"]
    if conflicts:return {**result,"state":"deferred","reason":"resource_busy","conflicts":conflicts}
    if min_ram and disk<2:return {**result,"state":"deferred","reason":"resource_floor"}
    return {**result,"state":"ready","reason":"policy_match"}
