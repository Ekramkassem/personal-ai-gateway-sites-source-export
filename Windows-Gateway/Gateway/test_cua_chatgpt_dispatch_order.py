import unittest
from unittest.mock import patch
import cua_desktop_adapter as cua


class ChatGPTDispatchOrderTests(unittest.TestCase):
    def make_session(self, events):
        s = cua.CuaSession.__new__(cua.CuaSession)
        s.target = {"pid": 321, "hwnd": 654, "exe": "ChatGPT.exe", "title": "ChatGPT", "created": 2.0}
        s.ui = object()
        s.pid = 321
        s.window_id = 654
        s.session = "test-chatgpt-session"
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
        s.check = lambda foreground=False: events.append(("check", foreground))
        s.activate_window = lambda: events.append("activate_window")
        s.snapshot = lambda include_screenshot=False: {
            "window_bounds": {"x": 100, "y": 200, "width": 800, "height": 600}
        }
        s._input_call = lambda tool, args, timeout=15: events.append((tool, args.copy()))
        return s

    def test_chatgpt_clipboard_cua_hotkey_pointer_and_enter_order(self):
        events = []
        s = self.make_session(events)

        def fake_call(tool, args, session, timeout=15):
            events.append((tool, args.copy()))
            return {"ok": True}

        with patch.object(cua, "call", side_effect=fake_call), patch.object(cua.time, "sleep"):
            s.step({"action": "insert_text", "text": "Quick test"})
            s.step({"action": "key", "key": "enter"})

        names = [e[0] if isinstance(e, tuple) else e for e in events]
        self.assertLess(names.index("clipboard_write"), names.index("activate_window"))
        self.assertLess(names.index("activate_window"), names.index("move_cursor"))
        self.assertLess(names.index("move_cursor"), names.index("hotkey"))
        hotkeys = [e[1]["keys"] for e in events if isinstance(e, tuple) and e[0] == "hotkey"]
        self.assertEqual(hotkeys, [["ctrl", "v"]])
        enters = [e for e in events if isinstance(e, tuple) and e[0] == "press_key" and e[1].get("key") == "ENTER"]
        self.assertEqual(len(enters), 1)
        self.assertTrue(s._chatgpt_submitted)
        self.assertFalse(s._gemini_submitted)

    def test_chatgpt_duplicate_submit_blocked(self):
        events = []
        s = self.make_session(events)

        def fake_call(tool, args, session, timeout=15):
            events.append((tool, args.copy()))
            return {"ok": True}

        with patch.object(cua, "call", side_effect=fake_call), patch.object(cua.time, "sleep"):
            s.step({"action": "insert_text", "text": "Quick test"})
            s.step({"action": "key", "key": "enter"})
            with self.assertRaisesRegex(RuntimeError, "Duplicate ChatGPT prompt dispatch"):
                s.step({"action": "insert_text", "text": "Quick test"})
            with self.assertRaisesRegex(RuntimeError, "Duplicate Gemini Enter|Duplicate ChatGPT Enter"):
                s.step({"action": "key", "key": "enter"})


if __name__ == "__main__":
    unittest.main()
