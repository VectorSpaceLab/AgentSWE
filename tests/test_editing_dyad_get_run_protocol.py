"""Dyad's run-local `get_run` read and the published action protocol agree with the harness.

The lower agent is told that `get_run` takes the owner IDs plus the run ID, and input/03 makes chat ownership part
of every read. The dispatcher used to rebuild the payload as `{appId, runId}`, so a `chatId` the model supplied
never reached the product, and the evaluator's own post-attestation gate probe read the run without a chat. Both
now forward `{appId, chatId, runId}`; input/02 states the retained read shapes, the Builder-runnable public probe
reads the run and its own control receipt with those shapes, and the lower protocol states the same ordering rules
as input/02 instead of calling the payload shapes "order neutral" (stdlib unittest, no Node needed).
"""
from __future__ import annotations

import importlib.util
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASK = ROOT / "tasks" / "editing" / "dyad-acceptance-driven"
TREE = TASK / "tree"


def load_contract():
    name = "dyad_scenario_contract_protocol_test"
    spec = importlib.util.spec_from_file_location(name, TREE / "evaluator" / "scenario_contract.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve the defining module through sys.modules
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def case_block(source: str, label: str) -> str:
    start = source.index(f'case "{label}": {{')
    end = source.index("\n      case ", start + 1)
    return source[start:end]


def rules_block(text: str) -> str:
    start = text.index("### General action ordering and evidence rules")
    rules = text[start:]
    end = rules.index("- G9.")
    end = rules.index("\n\n", end)
    return " ".join(rules[:end].split())


class DyadGetRunProtocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = (TREE / "environment" / "scenario_chat_flow.test.ts").read_text(encoding="utf-8")
        cls.interface = (TREE / "input" / "02_interface_and_delivery.md").read_text(encoding="utf-8")
        cls.contract = load_contract()

    def test_model_selected_get_run_forwards_the_chat(self):
        block = case_block(self.driver, "get_run")
        self.assertIn('invoke("acceptance:get-run", { appId: request.appId, chatId: request.chatId, '
                      'runId: request.runId })', block)

    def test_gate_probe_reads_the_run_with_its_bound_chat(self):
        block = case_block(self.driver, "get_attestation")
        probe = block[block.index('probeRead("acceptance:get-run"'):]
        probe = probe[:probe.index("});")]
        self.assertIn("chatId: binding.chat_id", probe)
        self.assertIn("runId: binding.run_id", probe)

    def test_other_read_forwarding_is_unchanged(self):
        self.assertIn("chatId: request.chatId,\n          sessionId: request.sessionId,", case_block(self.driver, "get_preview"))
        self.assertIn("chatId: request.chatId,\n          attestationId: request.attestationId,",
                      case_block(self.driver, "get_attestation"))

    def test_interface_states_the_retained_read_shapes(self):
        compact = " ".join(self.interface.split())
        for channel, shape in (("acceptance:get-run", "{ appId, chatId, runId }"),
                               ("acceptance:get-latest-run", "{ appId, chatId }"),
                               ("acceptance:get-control-receipt", "{ appId, chatId, runId, operationId }")):
            self.assertIn(f"{channel} input: {shape}", compact)

    def test_public_probe_uses_the_stated_shapes_for_its_own_reads(self):
        probe = (TREE / "dev_cases" / "assets" / "public_probe.integration.test.ts").read_text(encoding="utf-8")
        calls = re.findall(r"observation\.(\w+) = await (getRunHandler|receiptHandler)\(createFakeIpcEvent\(\[\]\), "
                           r"\{(.*?)\}\);", probe, flags=re.S)
        # the foreign-owner receipt read (appId + 1000) is a denial probe and keeps its shape
        own = {name: " ".join(body.split()) for name, _, body in calls if "+ 1000" not in body}
        self.assertEqual(set(own), {"snapshotAfterRetryEnvelope", "restartedRunEnvelope", "restartedReceiptEnvelope"})
        for name, body in own.items():
            self.assertIn("chatId: harness.chatId", body, name)
            self.assertIn("runId: snapshot.runId", body, name)

    def test_lower_protocol_publishes_order_and_exact_read_payloads(self):
        protocol = self.contract.ACTION_PROTOCOL
        self.assertNotIn("do not prescribe an order", protocol)
        compact = " ".join(protocol.split())
        self.assertIn("`get_run` requires `appId`, `chatId`, `runId`", compact)
        self.assertEqual(rules_block(protocol), rules_block(self.interface))
        for index in range(1, 10):
            self.assertIn(f"- G{index}.", protocol)

    def test_rules_name_no_case(self):
        rules = rules_block(self.interface)
        self.assertIsNone(re.search(r"\b(test|dev)_\d{3}\b", rules))

    def test_every_required_sequence_follows_g1_and_g9(self):
        for case_id, scenario in self.contract.SCENARIOS.items():
            actions = scenario.required_actions
            self.assertEqual(actions[:2], ("inspect_latest", "start_preview"), case_id)
            self.assertEqual(actions[-1], "finish", case_id)
            self.assertEqual(actions.count("finish"), 1, case_id)

    def test_backtranslation_copy_matches(self):
        self.assertEqual((TASK / "lang" / "en-backtranslation" / "input" / "02_interface_and_delivery.md").read_bytes(),
                         (TREE / "input" / "02_interface_and_delivery.md").read_bytes())


if __name__ == "__main__":
    unittest.main()
