"""Limited-user desktop helper. Wait for durable acknowledgement before input."""
import json
import sys
from pathlib import Path
if __name__ != "__main__":
    import psutil, desktop_actions as ui, owner_policy as policy
import hashlib
import uuid
import cua_desktop_adapter as cua


def run(payload, checkpoint=None):
    ui.require_interactive()
    ticket = payload.pop("ticket")
    operation = payload.pop("operation")
    exe, title = payload["exe"], payload["title"]
    if title == "Personal AI Gateway - local owner approval":
        raise PermissionError("Approval UI excluded")
    known_target = None
    discovery_session = "gateway-discovery-" + uuid.uuid4().hex
    def resolve():
        nonlocal known_target
        # Cua Driver is the primary window inventory. The existing Win32
        # identity probe independently confirms HWND/PID/process creation time.
        cua_windows = cua.list_windows(exe, title, discovery_session)
        native_matches = ui.targets(exe, title)
        matches = [
            m for m in native_matches
            if any(w["pid"] == m["pid"] and w["window_id"] == m["hwnd"]
                   for w in cua_windows)
        ]
        if operation == "execute":
            matches = [m for m in matches if (m["hwnd"], m["pid"], m["created"]) ==
                       (payload["hwnd"], payload["expected_pid"], payload["expected_created"])]
            if len(matches) != 1:
                # Enumeration omits hidden windows. Diagnose only the exact
                # identity already seen during this request, never restore it.
                if not matches and known_target is not None:
                    ui.minimized(known_target)
                raise PermissionError("Window identity changed")
            known_target = matches[0].copy()
        elif operation != "find":
            raise ValueError("Unknown operation")
        targets = []
        for match in matches:
            proc = psutil.Process(match["pid"])
            path = Path(proc.exe())
            if proc.create_time() != match["created"]:
                raise PermissionError("Process changed")
            with path.open("rb") as stream:
                sha = hashlib.file_digest(stream, "sha256").hexdigest()
            targets.append(dict(window=match, path=str(path), sha256=sha))
        scope = dict(kind=operation, **payload, targets=targets)
        if operation == "execute" and ui.minimized(matches[0]) is True:
            scope = dict(window_recovery="Restore and foreground this minimized window before the listed steps", **scope)
        return scope
    scope = resolve()
    if not policy.authorize(ticket, resolve) or resolve() != scope:
        return dict(denied=True, executed=False)
    matches = [m["window"] for m in scope["targets"]]
    if operation == "find":
        return dict(targets=[dict(m,minimized=ui.minimized(m)) for m in matches])
    restore = "window_recovery" in scope
    session = None
    dispatched = False
    def before_input():
        nonlocal dispatched
        if checkpoint and not dispatched:
            checkpoint("pre_input_validated")
            checkpoint("input_dispatched")
            dispatched = True
            # A database commit can block. Revalidate after the acknowledgement.
            if policy.ticket() != ticket:
                raise PermissionError("Policy changed during batch")
            if session is not None:
                session.check()
    if restore:
        if not checkpoint:raise PermissionError("Checkpoint unavailable")
        if policy.ticket()!=ticket or resolve()!=scope:
            return dict(denied=True,executed=False)
        before_input()
        if resolve()!=scope or policy.ticket()!=ticket:
            raise PermissionError("Restore state changed")
        ui.restore_approved(matches[0])
    session = cua.CuaSession(matches[0], ui)
    session.before_input = before_input
    results = []
    for step in payload["steps"]:
        if policy.ticket() != ticket:
            raise PermissionError("Policy changed during batch")
        if restore and not results:
            session.check(True)
        results.append(session.step(step))
    if dispatched:
        session.check()
        checkpoint("post_input_verified")
    receipt = dict(target=matches[0], results=results)
    if restore:receipt["restored"]=True
    return receipt


def checkpoint(stage):
    print("@"+stage, flush=True)
    if sys.stdin.buffer.readline(8) != b"ok\n":
        raise RuntimeError("Checkpoint unavailable")


def report(exc):
    # Never serialize exception text, source lines, paths, arguments or locals.
    category = "helper"
    frames = []
    tb = exc.__traceback__
    while tb:
        path = Path(tb.tb_frame.f_code.co_filename)
        if "pywinauto" in path.parts or "comtypes" in path.parts:
            category = "uia"
        if path.name in {"approved_desktop.py","desktop_actions.py","owner_policy.py","cua_desktop_adapter.py"}:
            frames.append([path.name,tb.tb_lineno])
        tb = tb.tb_next
    if isinstance(exc, ImportError):
        category = "dependency"
    elif isinstance(exc, PermissionError):
        category = "permission_policy"
    elif isinstance(exc, ValueError) and category == "helper":
        category = "validation"
    reason = {
        "Target lost foreground":"foreground",
        "Window identity changed":"identity",
        "Target identity changed":"identity",
        "Process changed":"identity",
        "Target unavailable":"unavailable",
        "Invalid window handle":"invalid_hwnd",
        "Target hidden":"hidden",
        "Target minimized":"minimized",
        "Restore state changed":"restore_changed",
        "Point obstructed or belongs to another window":"obstructed",
        "Point outside window":"coordinates",
        "Point outside primary screen":"screen",
        "Approval UI excluded":"excluded",
        "Policy changed during batch":"policy_changed",
        "Interactive user session required":"interactive",
        "Elevated desktop execution is prohibited":"elevated",
    }.get(str(exc))
    if reason in {"foreground","identity","unavailable","obstructed","coordinates","screen",
                  "invalid_hwnd","hidden","minimized","restore_changed"}:
        category = "validation"
    print("@error "+json.dumps([category,reason,type(exc).__name__,frames[-8:]]),
          file=sys.stderr,flush=True)


if __name__ == "__main__":
    try:
        checkpoint("helper_started")
        import psutil, desktop_actions as ui, owner_policy as policy
        payload = json.loads(sys.stdin.buffer.readline(32769))
        print(json.dumps(run(payload,checkpoint),ensure_ascii=True),flush=True)
    except Exception as exc:
        report(exc)
        raise SystemExit(1)
