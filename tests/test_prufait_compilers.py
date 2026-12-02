import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


CLI = Path(__file__).resolve().parents[1] / "prufait.py"
SPEC = importlib.util.spec_from_file_location("prufait", CLI)
prufait = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prufait)


class NoModelTests(unittest.TestCase):
    def test_no_model_rejects_unknown_lines_without_leaving_a_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "plan.json"
            result = subprocess.run(
                [sys.executable, str(CLI), "compile", "-", "--no-model", "-o", str(out)],
                input='# Export\nCheck that "Library" is visible.\nConfirm the "Help" screen opened.\n',
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("Line 3", result.stderr)
            self.assertIn("--no-model", result.stderr)
            self.assertFalse(out.exists())

    def test_literal_compile_does_not_require_selected_provider_credentials(self):
        for flags in (["--no-model"], ["--provider", "anthropic"], ["--provider", "openai"]):
            with self.subTest(flags=flags), patch.dict(os.environ, clear=True):
                result = subprocess.run(
                    [sys.executable, str(CLI), "compile", "-", *flags],
                    input='Check that "Library" is visible.\nManual: Check real hardware.',
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["steps"], [{"action": "see", "label": "Library"}])


class CompilerProviderTests(unittest.TestCase):
    @staticmethod
    def output(action="see", **fields):
        return json.dumps({"action": action, "label": None, "identifier": None, "role": None,
                           "path": None, "text": None, **fields})

    def test_claude_sends_only_unmatched_line_with_native_schema(self):
        response = {"stop_reason": "end_turn", "content": [{"type": "text", "text": self.output(label="Saved")}]}
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}, clear=True), \
                patch.object(prufait, "compiler_json", return_value=response) as post:
            plan = prufait.parse_checklist(
                '# Private title\nTap "Private literal".\nExpect to find "Saved" on the screen.\n'
                'Manual: Private hardware test.', "anthropic", "test-claude",
            )
        self.assertEqual(plan["steps"][-1], {"action": "see", "label": "Saved"})
        post.assert_called_once()
        url, headers, payload, _ = post.call_args.args
        self.assertEqual(url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(headers["x-api-key"], "test-key")
        self.assertEqual(payload["model"], "test-claude")
        prompt, = payload["messages"]
        self.assertTrue(prompt["content"].endswith('Expect to find "Saved" on the screen.'))
        self.assertNotIn("Private", prompt["content"])
        self.assertNotIn("tools", payload)
        self.assertEqual(payload["output_config"]["format"]["schema"]["additionalProperties"], False)

    def test_openai_compatible_loopback_supports_no_key_and_strict_schema(self):
        response = {"choices": [{"finish_reason": "stop", "message": {"content": self.output(label="Done")}}]}
        with patch.dict(os.environ, {"OPENAI_BASE_URL": "http://[::1]:8080/custom/v1/"}, clear=True), \
                patch.object(prufait, "compiler_json", return_value=response) as post:
            plan = prufait.parse_checklist('Confirm that "Done" can be seen.', "openai", "fixture")
        self.assertEqual(plan["steps"], [{"action": "see", "label": "Done"}])
        url, headers, payload, _ = post.call_args.args
        self.assertEqual(url, "http://[::1]:8080/custom/v1/chat/completions")
        self.assertNotIn("Authorization", headers)
        self.assertIs(payload["response_format"]["json_schema"]["strict"], True)

    def test_provider_cannot_invent_a_label_or_turn_a_step_into_an_action_only_plan(self):
        for action, label in (("see", "Invented"), ("tap", "Saved")):
            response = {"choices": [{"finish_reason": "stop", "message": {"content": self.output(action, label=label)}}]}
            with self.subTest(action=action), patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=True), \
                    patch.object(prufait, "compiler_json", return_value=response):
                with self.assertRaisesRegex(prufait.Invalid, "literal step|assertion"):
                    prufait.parse_checklist('Expect to find "Saved".', "openai", "fixture")

    def test_external_plain_http_is_rejected_before_sending_credentials(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key", "OPENAI_BASE_URL": "http://example.com/v1"}, clear=True), \
                patch.object(prufait, "compiler_json") as post:
            with self.assertRaisesRegex(prufait.Invalid, "HTTPS"):
                prufait.parse_checklist('Expect to find "Saved".', "openai", "fixture")
        post.assert_not_called()

    def test_refusal_and_truncated_output_cannot_be_executed(self):
        for provider, env, response in (
            ("anthropic", {"ANTHROPIC_API_KEY": "test-key"},
             {"stop_reason": "refusal", "content": [{"type": "text", "text": self.output(label="Saved")}]}),
            ("openai", {"OPENAI_API_KEY": "test-key"},
             {"choices": [{"finish_reason": "length", "message": {"content": self.output(label="Saved")}}]}),
        ):
            with self.subTest(provider=provider), patch.dict(os.environ, env, clear=True), \
                    patch.object(prufait, "compiler_json", return_value=response):
                with self.assertRaisesRegex(prufait.Invalid, "refused|did not finish"):
                    prufait.parse_checklist('Expect to find "Saved".', provider, "fixture")


if __name__ == "__main__":
    unittest.main()
