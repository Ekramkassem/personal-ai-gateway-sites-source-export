"""Bounded, durable inspection cycles built on the existing local plan engine."""
import plan_engine as p
import plan_scheduler as scheduler
import coordination as coord

GOALS={
    "runtime_health":("resources","maintenance_status","review_receipts"),
    "gateway_health":("resources","gateway_sources","maintenance_status","review_receipts"),
    "project_health":("resources","project_snapshot","maintenance_status","review_receipts"),
}
def preview(goal):
    if not isinstance(goal,str) or goal not in GOALS:raise ValueError("Unknown inspection goal")
    return {"goal":goal,"version":"agent-loop-v1",**p.preview(list(GOALS[goal])),"automatic_repair":False,"external_dispatch":False,"schedule_opt_in_required":True}
def state(plan_id):
    plan=p.status(plan_id)
    goal=next((g for g,s in GOALS.items() if list(s)==plan["steps"]),None)
    if goal is None:raise ValueError("Not an agent-loop inspection plan")
    report=plan["results"][-1]["value"] if plan["state"]=="completed" else None
    return {"goal":goal,"plan_id":plan["id"],"digest":plan["digest"],"state":plan["state"],"next_step":plan["next_step"],"total_steps":len(plan["steps"]),"receipts":plan["results"],"review":report,"external_dispatch":False}
def start(goal,digest,request_id,schedule=False):
    if type(schedule) is not bool:raise ValueError("Explicit scheduling preference required")
    if request_id is None:raise ValueError("Stable request ID required")
    spec=preview(goal)
    plan=p.create(spec["steps"],digest,request_id=request_id)
    if schedule and plan["state"] in ("queued","running"):
        scheduler.schedule(plan["id"],digest)
    return state(plan["id"])
def tick(plan_id,budget=3):
    if type(budget) is not int or not 1<=budget<=4:raise ValueError("Step budget must be 1..4")
    before=state(plan_id)
    if before["state"] in ("completed","cancelled","failed"):return before
    try:p.run(plan_id,budget)
    except coord.ResourceBusy as e:
        return {**state(plan_id),"deferred":"resource_busy","conflicts":e.conflicts}
    except Exception:
        after=state(plan_id)
        if after["state"]=="failed":return {**after,"needs_operator_review":True}
        raise
    return state(plan_id)
