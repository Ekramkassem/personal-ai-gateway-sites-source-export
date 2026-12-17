import unittest
from unittest.mock import patch
import cua_desktop_adapter as cua


class GeminiDispatchOrderTests(unittest.TestCase):
    def make_session(self, events):
        s = cua.CuaSession.__new__(cua.CuaSession)
        s.target = {"pid": 123, "hwnd": 456, "exe": "Gemini.exe", "title": "Gemini", "created": 1.0}
        s.ui = object()
        s.pid = 123
        s.window_id = 456
        s.session = "test-session"
        s.deadline = 10**12
        s.before_input = lambda: events.append("before_input")
        s.focused = None
        s.legacy = None
        s.last_capture_id = None
        s.last_text_input_at = None
        s._gemini_clipboard_ready = False
        s._gemini_prompt_opened = False
        s._gemini_pasted = False
        s._gemini_submitted = False
        s._chatgpt_clipboard_ready = False
        s._chatgpt_pasted = False
        s._chatgpt_submitted = False
        s.snapshot = lambda include_screenshot=False: {"window_bounds": {"x": 100, "y": 200, "width": 800, "height": 600}}
        s.check = lambda foreground=False: events.append(("check", foreground))
        s.activate_window = lambda: events.append("activate_window")
        s._input_call = lambda tool, args, timeout=15: events.append((tool, args.copy()))
        return s

    def test_exact_single_submit_order(self):
        events = []
        s = self.make_session(events)

        def fake_call(tool, args, session, timeout=15):
            events.append((tool, args.copy()))
            return {"ok": True}

        with patch.object(cua, "call", side_effect=fake_call), patch.object(cua.time, "sleep"):
            s.step({"action": "insert_text", "text": "test prompt"})
            s.step({"action": "key", "key": "enter"})

        actions = [e[0] if isinstance(e, tuple) and isinstance(e[0], str) else e
                   for e in events]
        self.assertLess(actions.index("clipboard_write"), actions.index("activate_window"))
        self.assertLess(actions.index("activate_window"), actions.index("hotkey"))
        hotkeys = [e[1]["keys"] for e in events if isinstance(e, tuple) and e[0] == "hotkey"]
        self.assertEqual(hotkeys, [["shift", "escape"], ["ctrl", "v"]])
        enters = [e for e in events if isinstance(e, tuple) and e[0] == "press_key" and e[1].get("key") == "ENTER"]
        self.assertEqual(len(enters), 1)
        self.assertTrue(s._gemini_submitted)

    def test_duplicate_paste_and_enter_are_blocked(self):
        events = []
        s = self.make_session(events)

        def fake_call(tool, args, session, timeout=15):
            events.append((tool, args.copy()))
            return {"ok": True}

        with patch.object(cua, "call", side_effect=fake_call), patch.object(cua.time, "sleep"):
            s.step({"action": "insert_text", "text": "test prompt"})
            s.step({"action": "key", "key": "enter"})
            with self.assertRaisesRegex(RuntimeError, "Duplicate Gemini prompt"):
                s.step({"action": "insert_text", "text": "test prompt"})
            with self.assertRaisesRegex(RuntimeError, "Duplicate Gemini Enter"):
                s.step({"action": "key", "key": "enter"})

    def test_no_automatic_retry_helper(self):
        self.assertFalse(hasattr(cua.CuaSession, "_retry_gemini_error_once"))

    def test_autotrigger_is_not_a_second_sender(self):
        from pathlib import Path
        script = Path(__file__).with_name("Gemini-Gateway-AutoTrigger.ps1").read_text(encoding="utf-8")
        self.assertNotIn("SendKeys", script)
        self.assertNotIn("AppActivate", script)
        self.assertNotIn("GATEWAY_EXECUTE", script)
        self.assertIn("AutoTrigger performs no UI input", script)


    def test_generic_app_does_not_use_gemini_submit_sequence(self):
        events = []
        s = self.make_session(events)
        s.target["exe"] = "notepad.exe"
        with patch.object(cua, "call") as driver_call:
            with self.assertRaisesRegex(PermissionError, "Focus an exact editable element"):
                s.step({"action": "insert_text", "text": "generic"})
        driver_call.assert_not_called()
        self.assertNotIn("activate_window", events)


    def test_generic_app_insert_text_uses_focused_cua_element(self):
        events = []
        s = self.make_session(events)
        s.target["exe"] = "notepad.exe"
        s.focused = {"role": "Edit", "element_token": "notepad-edit", "is_password": False}
        with patch.object(cua.time, "sleep"):
            result = s.step({"action": "insert_text", "text": "generic"})
        self.assertEqual(result, {"action": "insert_text", "ok": True})
        calls = [e for e in events if isinstance(e, tuple) and e[0] == "type_text"]
        self.assertEqual([e[1]["text"] for e in calls], ["gene", "ric"])
        self.assertTrue(all(e[1]["element_token"] == "notepad-edit" for e in calls))
        self.assertFalse(any(e[0] in ("hotkey", "clipboard_write") for e in events if isinstance(e, tuple)))


if __name__ == "__main__":
    unittest.main()
