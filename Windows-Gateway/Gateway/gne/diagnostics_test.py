from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_GATEWAY_DIR = str(Path(__file__).resolve().parent.parent)
if _GATEWAY_DIR not in sys.path:
    sys.path.insert(0, _GATEWAY_DIR)

from gne import diagnostics


class DiagnosticsTests(unittest.TestCase):
    def test_report_is_json_serializable_and_versioned(self):
        report = diagnostics.probe_host()
        self.assertEqual(report["schema"], "gne.host-capabilities.v1")
        self.assertIn("runtime", report)
        self.assertIn("windows", report)
        self.assertIn("resources", report)
        self.assertIn("dependencies", report)
        self.assertIn("ripgrep", report)
        json.dumps(report, ensure_ascii=False)

    def test_non_windows_probe_is_graceful(self):
        with patch.object(diagnostics.os, "name", "posix"):
            result = diagnostics.probe_windows_capabilities()
        self.assertEqual(result, {"supported": False})

    def test_optional_module_missing_is_reported_without_raising(self):
        with patch.object(diagnostics.importlib.util, "find_spec", return_value=None):
            result = diagnostics._optional_module("missing_gne_dependency")
        self.assertFalse(result["available"])

    def test_format_report_is_valid_json(self):
        parsed = json.loads(diagnostics.format_host_report())
        self.assertEqual(parsed["schema"], "gne.host-capabilities.v1")


if __name__ == "__main__":
    unittest.main()
