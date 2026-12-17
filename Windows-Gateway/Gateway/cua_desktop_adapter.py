"""Cua Driver adapter for authenticated Gateway desktop jobs.

All desktop input is dispatched through the installed Cua Driver daemon.
The legacy UIA wrapper is used only to resolve legacy automation-id selectors
that Cua's public element schema does not expose.
"""
import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

DRIVER = Path(os.environ.get(
    "CUA_DRIVER_EXE",
    str(Path.home() / "AppData/Local/Programs/Cua/cua-driver/bin/cua-driver.exe"),
))
MAX_OUTPUT = 1_048_576
ROLES = {
    "Edit": {"Edit", "TextField", "Text Box"},
    "Button": {"Button"},
    "Text": {"Text", "StaticText"},
    "Hyperlink": {"Hyperlink", "Link"},
}


class CuaDriverError(RuntimeError):
    pass


def call(tool, args, session, timeout=15):
    if not DRIVER.is_file():
        raise CuaDriverError("CUA driver binary unavailable")
    if not isinstance(tool, str) or not tool or not isinstance(args, dict):
        raise ValueError("CUA request")
    payload = dict(args)
    payload["session"] = session
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [str(DRIVER), "call", tool],
            input=raw,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CuaDriverError("CUA call timed out") from exc
    if len(proc.stdout.encode("utf-8")) > MAX_OUTPUT or len(proc.stderr.encode("utf-8")) > 8192:
        raise CuaDriverError("CUA response budget exceeded")
    try:
        result = json.loads(proc.stdout)
    except (TypeError, ValueError) as exc:
        raise CuaDriverError("CUA returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise CuaDriverError("CUA response shape")
    if proc.returncode != 0:
        code = result.get("code") or result.get("error") or "command_failed"
        raise CuaDriverError("CUA command failed: " + str(code)[:80])
    refusal = result.get("refusal")
    if result.get("status") == "refused" or result.get("isError") is True:
        code = refusal.get("code") if isinstance(refusal, dict) else "tool_error"
        raise CuaDriverError("CUA refused operation: " + str(code)[:80])
    return result


def list_windows(exe, title, session):
    app = exe[:-4] if exe.lower().endswith(".exe") else exe
    result = call("list_windows", {"app": app}, session, timeout=10)
    rows = result.get("windows")
    if not isinstance(rows, list):
        raise CuaDriverError("CUA window inventory unavailable")
    return [
        row for row in rows
        if isinstance(row, dict)
        and row.get("title") == title
        and str(row.get("app_name", "")).casefold() == exe.casefold()
        and type(row.get("pid")) is int
        and type(row.get("window_id")) is int
    ]


class CuaSession:
    def __init__(self, target, ui):
        self.target = target
        self.ui = ui
        self.pid = target["pid"]
        self.window_id = target["hwnd"]
        self.session = "gateway-" + uuid.uuid4().hex
        self.deadline = time.monotonic() + 75
        self.before_input = lambda: None
        self.focused = None
        self.legacy = None
        self.last_capture_id = None
        self.last_text_input_at = None
        self._gemini_clipboard_ready = False
        self._gemini_prompt_opened = False
        self._gemini_pasted = False
        self._gemini_submitted = False
        self._chatgpt_clipboard_ready = False
        self._chatgpt_pasted = False
        self._chatgpt_submitted = False
        self.check()

    def check(self, foreground=False):
        if time.monotonic() > self.deadline:
            raise CuaDriverError("CUA session deadline")
        if self.ui.minimized(self.target):
            raise RuntimeError("Target minimized")
        # Recheck the exact HWND/PID/process creation identity before each call.
        current = self.ui.targets(self.target["exe"], self.target["title"])
        if not any(
            (m["hwnd"], m["pid"], m["created"]) ==
            (self.target["hwnd"], self.target["pid"], self.target["created"])
            for m in current
        ):
            raise PermissionError("Window identity changed")
        if foreground and self.ui.root(self.ui.win32gui.GetForegroundWindow()) != self.window_id:
            raise RuntimeError("Target lost foreground")

    def snapshot(self, include_screenshot=False):
        self.check()
        args = {
            "pid": self.pid,
            "window_id": self.window_id,
            "tree_format": "elements",
            "include_screenshot": bool(include_screenshot),
            "include_accessibility_tree": True,
            "max_elements": 5000,
            "timeout_ms": 10000,
        }
        capture_file = None
        if include_screenshot:
            capture_file = Path(tempfile.gettempdir()) / ("gateway-cua-" + uuid.uuid4().hex + ".png")
            args["screenshot_out_file"] = str(capture_file)
        state = call("get_window_state", args, self.session, timeout=20)
        if capture_file is not None:
            if not capture_file.is_file() or capture_file.stat().st_size < 64:
                raise CuaDriverError("CUA grounding screenshot unavailable")
            capture_file.unlink(missing_ok=True)
            self.last_capture_id = state.get("capture_id")
            if not isinstance(self.last_capture_id, str):
                raise CuaDriverError("CUA screenshot capture identity unavailable")
        if state.get("truncated") or state.get("elements_complete") is False:
            raise CuaDriverError("CUA accessibility tree incomplete")
        if state.get("pid") != self.pid or state.get("window_id") != self.window_id:
            raise CuaDriverError("CUA target identity mismatch")
        if not isinstance(state.get("elements"), list):
            raise CuaDriverError("CUA accessibility elements unavailable")
        return state

    def _input_call(self, tool, args, timeout=15):
        try:
            return call(tool, args, self.session, timeout=timeout)
        except CuaDriverError as exc:
            # CUA's documented escalation: try background first; only when
            # it explicitly refuses, retry once with focus-restoring foreground
            # delivery. Never retry an ambiguous or partially delivered call.
            if "background_unavailable" not in str(exc):
                raise
            retry = dict(args)
            retry["delivery_mode"] = "foreground"
            return call(tool, retry, self.session, timeout=timeout)

    def activate_window(self):
        """Bring the exact, already-validated target window to the foreground.
        Does not resize, restore, minimize, move the pointer, or target a child control.
        """
        self.check()
        self.before_input()
        self.check()
        call("bring_to_front", {
            "pid": self.pid,
            "window_id": self.window_id,
        }, self.session, timeout=10)
        # Verify the real Windows foreground HWND independently. Do not
        # compare a serialized CUA response field whose representation may
        # vary between driver builds.
        self.check(foreground=True)
        return {"action": "activate_window", "ok": True, "window_id": self.window_id}

    def _selector(self, step, state=None):
        selector = step.get("selector")
        if not isinstance(selector, dict) or not selector:
            raise ValueError("Exact UI selector required")
        if set(selector) - {"auto_id", "title", "control_type"}:
            raise ValueError("Unsupported selector fields")
        state = state or self.snapshot()
        wanted_label = selector.get("title")
        wanted_role = selector.get("control_type")
        legacy_element = None
        if selector.get("auto_id"):
            # Resolve legacy automation IDs locally, then bind the matching
            # semantic CUA element by exact accessible name or exact geometry.
            if self.legacy is None:
                self.legacy = self.ui.Session(self.target)
            legacy_element = self.legacy.element(step)
            if not wanted_label:
                wanted_label = str(legacy_element.element_info.name or "")
            if wanted_role is None:
                wanted_role = str(legacy_element.element_info.control_type)
        roles = ROLES.get(wanted_role, {wanted_role} if wanted_role else None)
        candidates = [
            e for e in state["elements"]
            if isinstance(e, dict)
            and (roles is None or e.get("role") in roles)
        ]
        matches = [e for e in candidates if wanted_label and e.get("label") == wanted_label]
        if not matches and legacy_element is not None:
            rect = legacy_element.rectangle()
            cx, cy = (rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2
            def distance(e):
                f = e.get("frame") or {}
                ex = f.get("x", 0) + f.get("w", 0) / 2
                ey = f.get("y", 0) + f.get("h", 0) / 2
                return (ex-cx)**2 + (ey-cy)**2
            ranked = sorted(candidates, key=distance)
            if not ranked or distance(ranked[0]) > 1600:
                raise ValueError("CUA element geometry not matched")
            if len(ranked) > 1 and abs(distance(ranked[0])-distance(ranked[1])) < 1:
                raise ValueError("Ambiguous CUA element geometry")
            matches = ranked[:1]
        if len(matches) != 1:
            raise ValueError("CUA element not uniquely identified")
        element = matches[0]
        if element.get("enabled") is not True:
            raise PermissionError("Element unavailable")
        if element.get("is_password") is True:
            raise PermissionError("Password controls are not supported")
        return element, state

    def _click_element(self, element, state):
        token = element.get("element_token")
        actions = element.get("actions") or []
        if isinstance(token, str) and "invoke" in actions:
            self.before_input()
            self.check()
            return self._input_call("click", {
                "pid": self.pid, "window_id": self.window_id,
                "element_token": token,
            })
        fresh = self.snapshot(include_screenshot=True)
        if fresh.get("ui_tree_revision") != state.get("ui_tree_revision"):
            raise RuntimeError("UI tree changed before CUA click")
        old_frame = element.get("frame") or {}
        matches = [
            e for e in fresh["elements"]
            if e.get("role") == element.get("role")
            and e.get("frame") == old_frame
        ]
        if len(matches) != 1:
            raise RuntimeError("CUA element frame changed before click")
        screenshot_frame = matches[0].get("screenshot_frame") or {}
        x = round(screenshot_frame.get("x", 0) + screenshot_frame.get("w", 0)/2)
        y = round(screenshot_frame.get("y", 0) + screenshot_frame.get("h", 0)/2)
        if x <= 0 or y <= 0:
            raise ValueError("CUA element has no screenshot-grounded frame")
        self.before_input()
        self.check()
        result = self._input_call("click", {
            "pid": self.pid, "window_id": self.window_id, "x": x, "y": y,
            "capture_id": self.last_capture_id,
            "ui_tree_revision": fresh.get("ui_tree_revision"),
        })
        self.last_capture_id = None
        return result

    def controls(self):
        state = self.snapshot()
        bounds = state.get("window_bounds") or {}
        rows = []
        for e in state["elements"]:
            frame = e.get("frame") or {}
            rows.append({
                "name": str(e.get("label") or "")[:160],
                "id": "",
                "type": str(e.get("role") or "")[:80],
                "enabled": bool(e.get("enabled")),
                "rect": [
                    round(frame.get("x", 0) - bounds.get("x", 0)),
                    round(frame.get("y", 0) - bounds.get("y", 0)),
                    round(frame.get("w", 0)),
                    round(frame.get("h", 0)),
                ],
                "is_password": bool(e.get("is_password", False)),
            })
        for e in state.get("observations", []):
            rows.append({
                "name": str(e.get("label") or "")[:160],
                "id": "",
                "type": str(e.get("role") or "")[:80],
                "enabled": False,
                "rect": [],
                "is_password": False,
            })
        return rows

    def capture(self, preview_region=None):
        folder = self.ui.ROOT / "Checkpoints"
        folder.mkdir(exist_ok=True)
        path = folder / ("ui-" + uuid.uuid4().hex + ".png")
        self.check()
        result = call("get_window_state", {
            "pid": self.pid,
            "window_id": self.window_id,
            "include_accessibility_tree": False,
            "include_screenshot": True,
            "screenshot_out_file": str(path),
            "max_image_dimension": 0,
        }, self.session, timeout=20)
        if not path.is_file() or path.stat().st_size < 64:
            raise CuaDriverError("CUA screenshot was not written")
        with path.open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                path.unlink(missing_ok=True)
                raise CuaDriverError("CUA screenshot format invalid")
        bounds = result.get("window_bounds") or {}
        return {
            "name": path.name,
            "width": bounds.get("width", 0),
            "height": bounds.get("height", 0),
            "bytes": path.stat().st_size,
            "coordinate_space": "window-relative pixels from Cua Driver",
        }

    def step(self, step):
        self.check()
        if not isinstance(step, dict):
            raise ValueError("Invalid desktop step")
        action = step.get("action")
        if action == "observe":
            return {"action": action, "controls": self.controls()}
        if action == "capture":
            return {"action": action, **self.capture(step.get("preview_region"))}
        if action == "focus":
            selector = step.get("selector")
            if (isinstance(selector, dict)
                    and selector.get("control_type") == "Window"
                    and selector.get("title") == self.target["title"]
                    and set(selector).issubset({"title", "control_type"})):
                self.activate_window()
                self.focused = None
                return {"action": action, "ok": True}
        if action in ("invoke", "focus", "set_text"):
            element, state = self._selector(step)
            if action == "set_text":
                if element.get("role") not in ROLES["Edit"]:
                    raise ValueError("Edit field required")
                value = step.get("text")
                if not isinstance(value, str) or len(value) > 1000:
                    raise ValueError("Bounded text required")
                if "set_value" not in (element.get("actions") or []):
                    raise ValueError("CUA element does not support value setting")
                self.before_input()
                self.check()
                self._input_call("set_value", {
                    "pid": self.pid, "window_id": self.window_id,
                    "element_token": element["element_token"], "value": value,
                })
                self.focused = element
                return {"action": action, "ok": True}
            self._click_element(element, state)
            if action == "focus":
                self.focused, _ = self._selector(step)
            else:
                self.focused = None
            return {"action": action, "ok": True}
        if action in ("type", "insert_text"):
            text = step.get("text")
            app_exe = self.target.get("exe", "").casefold()
            if action == "insert_text" and self.focused is None and app_exe in {"gemini.exe", "chatgpt.exe"}:
                if not isinstance(text, str) or not 1 <= len(text) <= 2000:
                    raise ValueError("Text length outside limits")
                if app_exe == "gemini.exe":
                    if self._gemini_clipboard_ready or self._gemini_prompt_opened or self._gemini_pasted or self._gemini_submitted:
                        raise RuntimeError("Duplicate Gemini prompt dispatch blocked")
                elif self._chatgpt_clipboard_ready or self._chatgpt_pasted or self._chatgpt_submitted:
                    raise RuntimeError("Duplicate ChatGPT prompt dispatch blocked")
                # CUA owns the complete desktop input path: clipboard write,
                # exact-window activation, visible pointer movement, hotkeys.
                self.check()
                self.before_input()
                call("clipboard_write", {"text": text}, self.session, timeout=10)
                if app_exe == "gemini.exe":
                    self._gemini_clipboard_ready = True
                else:
                    self._chatgpt_clipboard_ready = True
                self.activate_window()
                self.check(foreground=True)
                bounds = self.snapshot().get("window_bounds") or {}
                width = int(bounds.get("width", 0))
                height = int(bounds.get("height", 0))
                if width > 0 and height > 0:
                    call("move_cursor", {
                        "scope": "desktop",
                        "x": int(bounds.get("x", 0)) + width // 2,
                        "y": int(bounds.get("y", 0)) + height // 2,
                    }, self.session, timeout=10)
                if app_exe == "gemini.exe":
                    self._input_call("hotkey", {
                        "pid": self.pid, "window_id": self.window_id,
                        "keys": ["shift", "escape"],
                    })
                    self._gemini_prompt_opened = True
                    time.sleep(0.35)
                    self.check(foreground=True)
                self._input_call("hotkey", {
                    "pid": self.pid, "window_id": self.window_id,
                    "keys": ["ctrl", "v"],
                })
                if app_exe == "gemini.exe":
                    self._gemini_pasted = True
                else:
                    self._chatgpt_pasted = True
                self.last_text_input_at = time.monotonic()
                return {"action": action, "ok": True}
            if not isinstance(self.focused, dict):
                raise PermissionError("Focus an exact editable element before typing")
            if not isinstance(text, str) or not 1 <= len(text) <= (120 if action == "type" else 2000):
                raise ValueError("Text length outside limits")
            if self.focused.get("is_password") is True or self.focused.get("role") not in ROLES["Edit"]:
                raise PermissionError("Typing requires a verified non-password edit field")
            if action == "type" and not all(32 <= ord(ch) <= 126 for ch in text):
                raise ValueError("Physical typing is ASCII-only")
            self.before_input()
            self.check()
            # Gemini can intermittently reject an instantaneous full-prompt paste.
            # Send short literal chunks with a brief human-paced cadence instead.
            if action == "insert_text":
                chunk_size = 4
                for offset in range(0, len(text), chunk_size):
                    self.check()
                    self._input_call("type_text", {
                        "pid": self.pid, "window_id": self.window_id,
                        "element_token": self.focused["element_token"],
                        "text": text[offset:offset + chunk_size],
                        "literal": True,
                    })
                    if offset + chunk_size < len(text):
                        time.sleep(0.025)
                self.last_text_input_at = time.monotonic()
            else:
                self._input_call("type_text", {
                    "pid": self.pid, "window_id": self.window_id,
                    "element_token": self.focused["element_token"], "text": text,
                    "literal": True,
                })
            return {"action": action, "ok": True}
        if action == "key":
            key = step.get("key")
            if key == "enter" and (self._gemini_pasted or self._chatgpt_pasted):
                if (self._gemini_pasted and self._gemini_submitted) or (self._chatgpt_pasted and self._chatgpt_submitted):
                    raise RuntimeError("Duplicate Gemini Enter submission blocked")
                # Exactly one Enter for the pasted Gemini prompt. Mark before
                # dispatch so an ambiguous tool outcome can never cause replay.
                if self._gemini_pasted:
                    self._gemini_submitted = True
                else:
                    self._chatgpt_submitted = True
                if self.last_text_input_at is not None:
                    remaining = 1.0 - (time.monotonic() - self.last_text_input_at)
                    if remaining > 0:
                        time.sleep(remaining)
                    self.last_text_input_at = None
            if key == "ctrl+a":
                if not isinstance(self.focused, dict) or self.focused.get("role") not in ROLES["Edit"]:
                    raise PermissionError("Select an exact edit field before hotkey")
                self.before_input()
                self.check()
                self._input_call("hotkey", {
                    "pid": self.pid, "window_id": self.window_id,
                    "element_token": self.focused["element_token"], "keys": ["CTRL", "A"],
                })
            else:
                keymap = {"enter":"ENTER","esc":"ESC","backspace":"BACKSPACE","delete":"DELETE",
                          "left":"LEFT","right":"RIGHT","up":"UP","down":"DOWN","home":"HOME",
                          "end":"END","pageup":"PAGEUP","pagedown":"PAGEDOWN","space":"SPACE","tab":"TAB"}
                if key not in keymap:
                    raise ValueError("Key outside allowlist")
                self.before_input()
                self.check(foreground=key == "enter" and (self._gemini_pasted or self._chatgpt_pasted))
                args = {"pid": self.pid, "window_id": self.window_id, "key": keymap[key]}
                if isinstance(self.focused, dict):
                    args["element_token"] = self.focused["element_token"]
                self._input_call("press_key", args)
            return {"action": action, "ok": True}
        if action in ("click", "move", "drag", "scroll"):
            x, y = step.get("x"), step.get("y")
            if type(x) is not int or type(y) is not int:
                raise ValueError("Window-relative integer coordinates required")
            self.before_input()
            self.check()
            if action == "move":
                bounds = self.snapshot().get("window_bounds") or {}
                call("move_cursor", {
                    "scope":"desktop", "x":bounds.get("x",0)+x, "y":bounds.get("y",0)+y,
                }, self.session)
            else:
                grounded = self.snapshot(include_screenshot=True)
                revision = grounded.get("ui_tree_revision")
                if action == "click":
                    self._input_call("click", {
                        "pid":self.pid,"window_id":self.window_id,"x":x,"y":y,
                        "capture_id":self.last_capture_id,"ui_tree_revision":revision,
                    })
                    self.last_capture_id = None
                elif action == "drag":
                    tx, ty = step.get("to_x"), step.get("to_y")
                    if type(tx) is not int or type(ty) is not int:
                        raise ValueError("Drag destination required")
                    self._input_call("drag", {
                        "pid":self.pid,"window_id":self.window_id,
                        "from_x":x,"from_y":y,"to_x":tx,"to_y":ty,
                        "ui_tree_revision":revision,
                    })
                    self.last_capture_id = None
                else:
                    amount = step.get("amount")
                    if type(amount) is not int or not 1 <= abs(amount) <= 5:
                        raise ValueError("Invalid scroll")
                    self._input_call("scroll", {
                        "pid":self.pid,"window_id":self.window_id,
                        "x":x,"y":y,"direction":"up" if amount > 0 else "down",
                        "amount":abs(amount),"ui_tree_revision":revision,
                    })
                    self.last_capture_id = None
            return {"action": action, "ok": True}
        raise ValueError("Unknown action")
