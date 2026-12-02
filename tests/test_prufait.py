import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


CLI = Path(__file__).resolve().parents[1] / "prufait.py"


class PlanContractTests(unittest.TestCase):
    def check(self, *steps, manual=()):
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            plan.write_text(json.dumps({"version": 1, "title": "Export", "steps": steps, "manual": manual}))
            return subprocess.run([sys.executable, str(CLI), "check", str(plan)], capture_output=True, text=True)

    def test_no_automatic_pass_for_an_action_only_plan(self):
        result = self.check({"action": "tap", "label": "Save"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("assertion", result.stderr)

    def test_cannot_assert_a_host_file_outside_the_app(self):
        for path in ("/tmp/export.usdz", "tmp/../../export.usdz"):
            with self.subTest(path=path):
                result = self.check({"action": "file", "path": path})
                self.assertEqual(result.returncode, 2)
                self.assertIn("container-relative", result.stderr)

    def test_unrecognized_action_cannot_become_a_manual_skip(self):
        result = self.check({"action": "see", "label": "Saved"}, {"action": "shell", "label": "Export"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("shell", result.stderr)

    def test_check_works_without_simulator_or_model(self):
        result = self.check(
            {"action": "tap", "label": "Prepare Export"},
            {"action": "see", "label": "Save or Share"},
            {"action": "file", "path": "tmp/*/scan.usdz"},
            manual=["Capture a room on a LiDAR device"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["manual"], ["Capture a room on a LiDAR device"])

    def test_compiles_explicit_checks_in_order_without_executing_hardware_steps(self):
        result = subprocess.run(
            [sys.executable, str(CLI), "compile", "-", "--model", "not-a-real-model"],
            input='# Export smoke\n1. Check that “Library” is visible.\n2. Tap the "Help" button.\n'
                  '3. Check that "Support" is visible.\nManual: Check LiDAR on a phone.\n',
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        scenario = json.loads(result.stdout)
        self.assertEqual([(s["action"], s.get("label")) for s in scenario["steps"]],
                         [("see", "Library"), ("tap", "Help"), ("see", "Support")])
        self.assertEqual(scenario["manual"], ["Check LiDAR on a phone."])

    def test_no_model_typing_round_trips_through_stdin_check(self):
        compiled = subprocess.run(
            [sys.executable, str(CLI), "compile", "-", "--no-model"],
            input='Type "  O\\"Brien  " into "Name".\nCheck that "Save" is visible.\n',
            capture_output=True, text=True,
        )
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        checked = subprocess.run(
            [sys.executable, str(CLI), "check", "-"], input=compiled.stdout, capture_output=True, text=True,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["steps"][0],
                         {"action": "type", "label": "Name", "text": '  O"Brien  '})

    def test_run_stdin_rejects_bad_simulator_with_a_discovery_command(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "run"
            result = subprocess.run(
                [sys.executable, str(CLI), "run", "-", "--simulator", "iPhone",
                 "--bundle", "com.example.demo", "--out", str(out)],
                input=json.dumps({"version": 1, "title": "Demo", "steps": [{"action": "see", "label": "Home"}]}),
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            hint = "xcrun simctl list devices available" if sys.platform == "darwin" else "Replay needs macOS"
            self.assertIn(hint, result.stderr)
            self.assertFalse(out.exists())


class HelperTests(unittest.TestCase):
    def helper_sees(self, **environment):
        """What a stand-in for XcodeBuildMCP finds in its environment when prufait calls it."""
        spec = importlib.util.spec_from_file_location("prufait", CLI)
        prufait = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prufait)
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / "xcodebuildmcp"
            helper.write_text('#!/bin/sh\nprintf \'{"data":{"summary":{"status":"SUCCEEDED"},"switch":"%s"}}\' '
                              '"$XCODEBUILDMCP_SENTRY_DISABLED"\n')
            helper.chmod(0o755)
            kept = {k: v for k, v in os.environ.items() if k != "XCODEBUILDMCP_SENTRY_DISABLED"}
            with mock.patch.dict(os.environ, {**kept, **environment, "PATH": f"{directory}:{kept['PATH']}"}, clear=True):
                return prufait.mcp("UDID", "snapshot-ui", timeout=10)["switch"]

    def test_the_helper_is_told_not_to_report_unless_the_person_chose(self):
        self.assertEqual(self.helper_sees(), "true")
        self.assertEqual(self.helper_sees(XCODEBUILDMCP_SENTRY_DISABLED="false"), "false")


if __name__ == "__main__":
    unittest.main()
