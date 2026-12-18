import tempfile
import unittest
from pathlib import Path

import universal_coding_engine as engine


class UniversalCodingEngineTests(unittest.TestCase):
    def test_discovery_is_bounded_and_skips_dependencies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "package.json").write_text('{"name":"sample"}', encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text("print('ok')", encoding="utf-8")
            (root / "src" / "main_test.py").write_text("assert True", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "ignored.js").write_text("ignored", encoding="utf-8")
            result = engine.discover_project(root)
            self.assertEqual(result["project_name"], "tmp" if root.name == "tmp" else root.name)
            self.assertIn("package.json", result["manifests"])
            self.assertEqual(result["source_file_count"], 2)
            self.assertEqual(result["test_candidates"], ["src/main_test.py"])
            self.assertEqual(result["files"][0]["path"], "src/main.py")

    def test_classification_selects_fast_standard_and_deep(self):
        self.assertEqual(engine.classify_task("Fix a typo")["tier"], "fast")
        self.assertEqual(engine.classify_task("Add a new API endpoint")["tier"], "standard")
        self.assertEqual(engine.classify_task("Refactor architecture and performance")["tier"], "deep")

    def test_plan_is_model_neutral_and_dependency_ordered(self):
        project = {"project_name": "demo"}
        plan = engine.build_plan("Refactor architecture", project)
        self.assertFalse(plan["model_dispatch"])
        self.assertEqual(plan["steps"][0]["id"], "inspect")
        self.assertIn("decompose", [s["id"] for s in plan["steps"]])
        self.assertEqual(plan["steps"][-1]["id"], "checkpoint")

    def test_sessions_persist_receipts_and_reject_duplicate_step(self):
        with tempfile.TemporaryDirectory() as td:
            old_dir, old_db = engine.STATE_DIR, engine.DB
            try:
                engine.STATE_DIR = Path(td) / "state"
                engine.DB = engine.STATE_DIR / "sessions.sqlite3"
                project = Path(td) / "project"
                project.mkdir()
                plan = engine.build_plan("Fix a typo", {"project_name": "project"})
                session = engine.create_session(str(project), "Fix a typo", plan)
                sid = session["id"]
                first = plan["steps"][0]["id"]
                updated = engine.record_step(sid, first, "completed", {"read_only": True})
                self.assertEqual(updated["state"], "running")
                self.assertEqual(updated["current_step"], plan["steps"][1]["id"])
                with self.assertRaises(ValueError):
                    engine.record_step(sid, first, "completed", {"duplicate": True})
                self.assertEqual(engine.get_session(sid)["receipts"]["steps"][0]["step_id"], first)
                failed = plan["steps"][1]["id"]
                engine.record_step(sid, failed, "failed", {"error": "synthetic"})
                with self.assertRaises(ValueError):
                    engine.record_step(sid, plan["steps"][2]["id"], "completed", {"should_not_run": True})
            finally:
                engine.STATE_DIR, engine.DB = old_dir, old_db


if __name__ == "__main__":
    unittest.main()
