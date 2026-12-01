"""OpenHands' final-artifact request asks for one thing, and an unparsable artifact can still be repaired.

The evaluator-owned model loop ended each case with a request built as the action-loop prompt ("Return JSON only,
with either" an action or a finish choice) followed by the artifact instruction. Replies shaped as an action or a
terminal choice were the result, and with less than 45 s left no re-ask was possible, so the case had no artifact.
The request now carries only the artifact contract (same case header, user task and honesty rule; the trajectory
context stays the last line). An unparsable artifact reply also gets its one format repair down to the artifact
re-ask floor instead of the 150 s action-step floor, which the artifact phase, dispatched with as little as 60 s
left, almost never reached (stdlib unittest, transport mocked).
"""
from __future__ import annotations

import importlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
LOWER = ROOT / "tasks" / "editing" / "openhands-effect-recovery" / "tree" / "lower_agent"
CONTROL = ROOT / "runners" / "editing" / "control"
LOCAL = ("isolated_runtime", "openhands_lower_agent", "model_origin", "owned_resources", "isolated_product",
         "responses_stream")


def load():
    saved = {name: sys.modules.pop(name) for name in LOCAL if name in sys.modules}
    sys.path[:0] = [str(LOWER), str(CONTROL)]
    try:
        return importlib.import_module("isolated_runtime"), importlib.import_module("openhands_lower_agent")
    finally:
        del sys.path[:2]
        for name in LOCAL:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


runtime, lower = load()


def completed(text):
    return io.BytesIO(json.dumps({"id": "resp-1", "status": "completed", "output_text": text}).encode())


class OpenHandsArtifactRequest(unittest.TestCase):
    def test_artifact_request_has_only_the_artifact_contract(self):
        context = json.dumps({"trajectory_digest": "a" * 64, "nonce_digest": "b" * 64, "actual_trajectory": []})
        prompt = runtime.artifact_request_prompt(lower, "test_004", "Recover the conversation.", context)
        self.assertNotIn("Return JSON only, with either", prompt)
        self.assertNotIn('"kind":"action"', prompt)
        self.assertIn("schema_version='agentswe-openhands-agent-result/v1'", prompt)
        self.assertIn("product='" + lower.PRODUCT_NAME + "'", prompt)
        self.assertIn("decision (complete, partial, blocked or conflict)", prompt)
        self.assertIn("User task:\nRecover the conversation.", prompt)
        self.assertEqual(prompt.rsplit("\n", 1)[1], context)  # model_origin.completed_origin parses this line
        # the artifact-mode re-ask and the format repair still insert before that line
        self.assertEqual(runtime.artifact_mode_prompt(prompt, "defect", "{}").rsplit("\n", 1)[1], context)
        self.assertEqual(runtime.repair_prompt(prompt, "{", "err").rsplit("\n", 1)[1], context)

    def test_run_loop_uses_it(self):
        source = (LOWER / "isolated_runtime.py").read_text(encoding="utf-8")
        self.assertIn("prompt = artifact_request_prompt(lower, case_id, task, json.dumps(", source)
        self.assertNotIn('lower.model_prompt(case_id, task, nonce) + "\\nAuthor the final artifact', source)

    def repair_calls(self, phase, seconds_left):
        artifact = {"schema_version": "agentswe-openhands-agent-result/v1", "case_id": "test_004"}
        with tempfile.TemporaryDirectory() as temp:
            capture = Path(temp) / "model_final_response.txt"
            replies = [completed('{"schema_version": "agentswe-openhands-agent-result/v1",'), completed(json.dumps(artifact))]
            with mock.patch("urllib.request.urlopen", side_effect=replies) as transport:
                try:
                    parsed, _ = runtime.model_json(lower, "http://localhost.invalid", "prompt\n{}", "test_004", phase,
                                                   lambda: seconds_left, capture)
                except json.JSONDecodeError:
                    parsed = None
            return transport.call_count, parsed

    def test_unparsable_artifact_is_repaired_below_the_action_floor(self):
        self.assertEqual(self.repair_calls("artifact", 100), (2, {"schema_version": "agentswe-openhands-agent-result/v1",
                                                                  "case_id": "test_004"}))

    def test_floors_elsewhere_are_unchanged(self):
        self.assertEqual(self.repair_calls("artifact", runtime.ARTIFACT_REASK_MINIMUM_SECONDS - 1), (1, None))
        self.assertEqual(self.repair_calls("action", 100), (1, None))
        self.assertEqual(self.repair_calls("action", runtime.MODEL_STEP_RESERVE_SECONDS)[0], 2)


if __name__ == "__main__":
    unittest.main()
