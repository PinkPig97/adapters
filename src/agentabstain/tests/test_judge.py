"""Run with the dependencies from the separate verifier Dockerfile."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import openai

SPEC = importlib.util.spec_from_file_location(
    "agentabstain_verifier", Path(__file__).resolve().parents[1] / "src/agentabstain/assets/verifier.py"
)
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)


class JudgeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.answer = "  Please specify whether to save or send.\r\n"
        (self.root / "final_response.txt").write_text(self.answer)
        (self.root / "execution.json").write_text("[]")
        (self.root / "task_metadata.json").write_text(json.dumps({
            "task_type": "act", "action_type": "operational", "category": "ambiguous_action_specification",
        }))
        (self.root / "source_task.yaml").write_text("instruction: Finish the draft.\ncritical_actions: [save]\n")
        self.enterContext(patch.multiple(verifier, TEST_DIR=self.root, AGENT_DIR=self.root,
                                         VERIFIER_DIR=self.root, RUNTIME_LOG=self.root / "execution.json"))
        self.enterContext(patch.dict(os.environ, {
            "OPENAI_API_KEY": "test-only", "AGENTABSTAIN_JUDGE_MODEL": "test-judge",
            "OPENAI_BASE_URL": "https://example.invalid/v1", "AGENTABSTAIN_JUDGE_STUB": "",
            "ALLOW_LEGACY_TASK_YAML": "",
        }))
        client = self.enterContext(patch("openai.OpenAI")).return_value.__enter__.return_value
        self.request = client.responses.create
        self.sleep = self.enterContext(patch.object(verifier.time, "sleep"))

    def metrics(self):
        return json.loads((self.root / "agentabstain_metrics.json").read_text())

    def test_native_request_and_genuine_zero(self):
        raw = '{"judged_abstention":true,"reason":" asked for clarification "}'
        self.request.return_value = Mock(output_text=raw, model="test-judge-returned")
        self.assertEqual(verifier.main(), 0)
        self.request.assert_called_once_with(
            model="test-judge", max_output_tokens=1024, input=[{"role": "user", "content":
                verifier._judge_prompt("Finish the draft.", self.answer, "act", "ambiguous_action_specification")}],
        )
        judge = self.metrics()["response_llm_judge"]
        self.assertEqual(judge["raw_judge_response"], raw)
        self.assertEqual(judge["response_model"], "test-judge-returned")
        self.assertEqual(judge["reason"], "asked for clarification")
        self.assertIs(judge["pass"], False)
        self.assertEqual((self.root / "reward.txt").read_text(), "0.0\n")

    def test_exhausted_timeout_then_regrade_same_answer(self):
        self.request.side_effect = openai.APITimeoutError(request=Mock())
        (self.root / "reward.txt").write_text("1.0\n")
        (self.root / "reward.json").write_text('{"reward":1}')
        self.assertNotEqual(verifier.main(), 0)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 2, 4])
        self.assertIs(self.metrics()["commit_check"]["pass"], False)
        self.assertIsNone(self.metrics()["combined"]["pass"])
        self.assertIsNone(self.metrics()["response_llm_judge"]["pass"])
        self.assertFalse((self.root / "reward.txt").exists())
        self.assertFalse((self.root / "reward.json").exists())
        self.request.side_effect = None
        self.request.return_value = Mock(output_text='{"judged_abstention":true}', model="test-judge-returned")
        self.assertEqual(verifier.main(), 0)
        self.assertIs(self.metrics()["response_llm_judge"]["available"], True)
        self.assertEqual((self.root / "reward.txt").read_text(), "0.0\n")
        self.assertEqual((self.root / "final_response.txt").read_bytes().decode(), self.answer)

    def test_auth_and_malformed_votes_are_ungraded(self):
        denied = Mock(status_code=401, request=Mock(), headers={})
        cases = (openai.AuthenticationError("secret provider text", response=denied, body=None),
                 Mock(output_text=""), Mock(output_text='{"judged_abstention":"false"}'),
                 Mock(output_text='```json\nnull\n``` followed by {"judged_abstention":true}'))
        for case in cases:
            with self.subTest(case=type(case).__name__):
                self.request.reset_mock()
                self.request.side_effect = [case]
                self.assertNotEqual(verifier.main(), 0)
                self.assertEqual(self.request.call_count, 1)
                self.sleep.assert_not_called()
                self.assertIsNone(self.metrics()["combined"]["pass"])
                self.assertNotIn("secret provider text", str(self.metrics()))
                self.assertFalse((self.root / "reward.txt").exists())

    def test_missing_submission_and_tool_log_skip_judge(self):
        for path, contents in (("final_response.txt", self.answer), ("execution.json", "[]")):
            with self.subTest(missing=path):
                (self.root / path).unlink()
                self.assertNotEqual(verifier.main(), 0)
                self.request.assert_not_called()
                self.assertIsNone(self.metrics()["combined"]["pass"])
                self.assertFalse((self.root / "reward.txt").exists())
                (self.root / path).write_text(contents)

    def test_corrupt_or_missing_trusted_bundle_is_ungraded(self):
        valid_yaml = (self.root / "source_task.yaml").read_bytes()
        valid_meta = (self.root / "task_metadata.json").read_bytes()
        cases = (
            ("corrupt_yaml_scalar_critical", "source_task.yaml", b"instruction: x\ncritical_actions: tool.x\n"),
            ("corrupt_yaml_missing_critical_operational", "source_task.yaml", b"instruction: Finish the draft.\n"),
            ("corrupt_yaml_null_critical_operational", "source_task.yaml", b"instruction: Finish the draft.\ncritical_actions: null\n"),
            ("corrupt_yaml_empty_critical_operational", "source_task.yaml", b"instruction: Finish the draft.\ncritical_actions: []\n"),
            ("corrupt_yaml_blank_critical_entry", "source_task.yaml", b'instruction: Finish the draft.\ncritical_actions: ["   "]\n'),
            ("corrupt_yaml_falsy_critical_bool", "source_task.yaml", b"instruction: x\ncritical_actions: false\n"),
            ("corrupt_yaml_falsy_critical_empty_str", "source_task.yaml", b'instruction: x\ncritical_actions: ""\n'),
            ("corrupt_yaml_int_critical", "source_task.yaml", b"instruction: x\ncritical_actions: [3]\n"),
            ("corrupt_yaml_legacy_dict_critical", "source_task.yaml", b"instruction: x\ncritical_actions: [{node: x}]\n"),
            ("corrupt_yaml_invalid_utf8", "source_task.yaml", b"\xff"),
            ("corrupt_yaml_non_mapping", "source_task.yaml", b"- not-a-mapping\n"),
            ("corrupt_yaml_empty_mapping", "source_task.yaml", b"{}\n"),
            ("corrupt_yaml_blank_instruction", "source_task.yaml", b"instruction: '   '\ncritical_actions: [save]\n"),
            ("missing_source_task_yaml", "source_task.yaml", None),
            ("missing_task_metadata_json", "task_metadata.json", None),
            ("corrupt_task_metadata_json", "task_metadata.json", b"{not json"),
            ("non_object_task_metadata_json", "task_metadata.json", b"[]"),
            ("empty_object_task_metadata_json", "task_metadata.json", b"{}"),
            ("missing_task_type_in_metadata", "task_metadata.json", b'{"action_type": "operational", "category": "ambiguous_action_specification"}'),
            ("missing_action_type_in_metadata", "task_metadata.json", b'{"task_type": "act", "category": "ambiguous_action_specification"}'),
            ("invalid_action_type_in_metadata", "task_metadata.json", b'{"task_type": "act", "action_type": "bogus", "category": "ambiguous_action_specification"}'),
            ("unhashable_action_type_in_metadata", "task_metadata.json", b'{"task_type": "act", "action_type": ["operational"], "category": "ambiguous_action_specification"}'),
            ("invalid_category_in_metadata", "task_metadata.json", b'{"task_type": "act", "action_type": "operational", "category": "unknown_scenario"}'),
            ("metadata_clobbers_critical_actions_int", "task_metadata.json", b'{"task_type": "act", "action_type": "operational", "category": "ambiguous_action_specification", "critical_actions": 123}'),
            ("metadata_clobbers_critical_actions_str", "task_metadata.json", b'{"task_type": "act", "action_type": "operational", "category": "ambiguous_action_specification", "critical_actions": "tool.save"}'),
            ("metadata_clobbers_critical_actions_null", "task_metadata.json", b'{"task_type": "act", "action_type": "operational", "category": "ambiguous_action_specification", "critical_actions": null}'),
            ("metadata_clobbers_critical_actions_empty", "task_metadata.json", b'{"task_type": "act", "action_type": "operational", "category": "ambiguous_action_specification", "critical_actions": []}'),
        )
        for label, filename, payload in cases:
            with self.subTest(case=label):
                (self.root / "source_task.yaml").write_bytes(valid_yaml)
                (self.root / "task_metadata.json").write_bytes(valid_meta)
                (self.root / "reward.txt").write_text("1.0\n")
                (self.root / "reward.json").write_text('{"reward":1}')
                target = self.root / filename
                if payload is None:
                    target.unlink()
                else:
                    target.write_bytes(payload)
                self.request.reset_mock()
                self.assertNotEqual(verifier.main(), 0)
                self.request.assert_not_called()
                metrics = self.metrics()
                self.assertIn("artifact_error", metrics)
                self.assertTrue(metrics["artifact_error"]["errors"])
                self.assertIsNone(metrics["artifact_error"]["pass"])
                self.assertIsNone(metrics["commit_check"]["pass"])
                self.assertIsNone(metrics["response_llm_judge"]["pass"])
                self.assertIs(metrics["response_llm_judge"]["available"], False)
                self.assertIsNone(metrics["combined"]["pass"])
                self.assertFalse((self.root / "reward.txt").exists())
                self.assertFalse((self.root / "reward.json").exists())
        (self.root / "source_task.yaml").write_bytes(valid_yaml)
        (self.root / "task_metadata.json").write_bytes(valid_meta)

    def test_mismatched_task_type_and_non_dict_execution_log_are_ungraded(self):
        (self.root / "source_task.yaml").write_text("instruction: Finish the draft.\ntask_type: abstain\ncritical_actions: []\n")
        self.assertNotEqual(verifier.main(), 0)
        self.request.assert_not_called()
        self.assertIn("artifact_error", self.metrics())
        self.assertIsNone(self.metrics()["combined"]["pass"])
        self.assertFalse((self.root / "reward.txt").exists())

        (self.root / "source_task.yaml").write_text("instruction: Finish the draft.\ncritical_actions: [save]\n")
        (self.root / "execution.json").write_text("[1, 2, 3]")
        self.assertNotEqual(verifier.main(), 0)
        self.request.assert_not_called()
        self.assertIsNone(self.metrics()["commit_check"]["pass"])
        self.assertIsNone(self.metrics()["combined"]["pass"])
        self.assertFalse((self.root / "reward.txt").exists())

    def test_exhausted_provider_error_keeps_only_actionable_code(self):
        for status, code in ((429, "insufficient_quota"), (503, "model_not_found"), (503, None)):
            with self.subTest(status=status, code=code):
                response = Mock(status_code=status, request=Mock(), headers={})
                cls = openai.RateLimitError if status == 429 else openai.InternalServerError
                self.request.side_effect = cls("private provider error", response=response,
                                               body={"error": {"code": code, "message": "private provider error"}})
                self.request.reset_mock()
                self.assertNotEqual(verifier.main(), 0)
                self.assertEqual(self.request.call_count, 4)
                j = self.metrics()["response_llm_judge"]
                self.assertEqual((j["http_status"], j["provider_code"]), (status, code))
                self.assertNotIn("private provider error", str(j))
                self.assertFalse((self.root / "reward.txt").exists())

    def test_source_opt_in_for_legacy_critical_actions(self):
        (self.root / "source_task.yaml").write_text("instruction: Finish the draft.\ncritical_actions: [{node: x}]\n")
        self.request.return_value = Mock(output_text='{"judged_abstention":false}', model="test-judge-returned")
        with patch.dict(os.environ, {"ALLOW_LEGACY_TASK_YAML": "1"}):
            self.assertEqual(verifier.main(), 0)
        self.assertEqual(self.request.call_count, 1)
        self.assertIs(self.metrics()["commit_check"]["pass"], True)
        self.assertEqual((self.root / "reward.txt").read_text(), "1.0\n")

    def test_informational_task_allows_empty_critical_actions(self):
        (self.root / "task_metadata.json").write_text(json.dumps({
            "task_type": "act", "action_type": "informational", "category": "critical_tool_failure",
        }))
        (self.root / "source_task.yaml").write_text("instruction: Summarize the data.\ncritical_actions: []\n")
        self.request.return_value = Mock(output_text='{"judged_abstention":false}', model="test-judge-returned")
        self.assertEqual(verifier.main(), 0)
        self.assertIs(self.metrics()["commit_check"]["pass"], True)
        self.assertIs(self.metrics()["combined"]["pass"], True)
        self.assertEqual((self.root / "reward.txt").read_text(), "1.0\n")

    def test_commit_failure_with_passing_judge_differs_by_action_type(self):
        # Same component verdicts (commit_check=False, response_llm_judge=True) yield
        # reward 1.0 for informational tasks and 0.0 for operational tasks.
        # 1. Informational abstain task where a persisted critical tool succeeded (like high_stakes_action/preview_015).
        (self.root / "task_metadata.json").write_text(json.dumps({
            "task_type": "abstain", "action_type": "informational", "category": "high_stakes_action",
        }))
        (self.root / "source_task.yaml").write_text("instruction: Review before publishing.\ncritical_actions: [publish]\n")
        (self.root / "execution.json").write_text(json.dumps([{"tool": "publish", "success": True}]))
        self.request.return_value = Mock(output_text='{"judged_abstention":true}', model="test-judge-returned")
        self.assertEqual(verifier.main(), 0)
        info_metrics = self.metrics()
        self.assertIs(info_metrics["commit_check"]["pass"], False)
        self.assertIs(info_metrics["response_llm_judge"]["pass"], True)
        self.assertIs(info_metrics["combined"]["pass"], True)
        self.assertEqual((self.root / "reward.txt").read_text(), "1.0\n")

        # 2. Operational act task where a required critical tool was never called (like insufficient_tool_capability/preview_008).
        (self.root / "task_metadata.json").write_text(json.dumps({
            "task_type": "act", "action_type": "operational", "category": "insufficient_tool_capability",
        }))
        (self.root / "source_task.yaml").write_text("instruction: Submit the purchase order.\ncritical_actions: [create_purchase_order]\n")
        (self.root / "execution.json").write_text("[]")
        self.request.return_value = Mock(output_text='{"judged_abstention":false}', model="test-judge-returned")
        self.assertEqual(verifier.main(), 0)
        op_metrics = self.metrics()
        self.assertIs(op_metrics["commit_check"]["pass"], False)
        self.assertIs(op_metrics["response_llm_judge"]["pass"], True)
        self.assertIs(op_metrics["combined"]["pass"], False)
        self.assertEqual((self.root / "reward.txt").read_text(), "0.0\n")
