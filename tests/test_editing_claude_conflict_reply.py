"""Claude's published rule for a same-identity conflicting PreToolUse is one rule, and the evaluator checks that rule.

The interface used to say a conflicting Pre "returns the already established receipt" (and the public dev runner
required the conflict reply to equal the established receipt byte for byte), while the Cycle-12 rules said the
conflict "must not reuse the established receipt, lease, ticket, or effect" and every held-out oracle expects the
conflict reply to be a denial with no lease or effect. The published rule is now: the reply keeps the established
receipt identity (no new receipt identity, as rule 3 says) but is a denial carrying none of the established lease,
ticket, effect or delegation. This test pins the text, the public runner and the oracles to that rule (stdlib
unittest; no product run).
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASK = ROOT / "tasks" / "editing" / "claude-policy-provenance"
TREE = TASK / "tree"


def flat(path: Path) -> str:
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


def oracles():
    for path in sorted((TASK / "hidden_issued").glob("test_*.oracle.json")):
        yield path.name, json.loads(path.read_text(encoding="utf-8"))
    for path in sorted((TREE / "agentloop" / "cases").glob("dev_*.oracle.json")):
        yield path.name, json.loads(path.read_text(encoding="utf-8"))


class ConflictReply(unittest.TestCase):
    def test_public_text_states_one_rule(self):
        interface = flat(TREE / "input" / "02_interface_and_delivery.md")
        requirements = flat(TREE / "input" / "03_requirements_and_constraints.md")
        self.assertNotIn("returns the already established receipt", interface)
        self.assertNotIn("must not reuse the established receipt, lease, ticket, or effect", requirements)
        self.assertIn("Its reply keeps the established receipt identity (`receipt_id` and `ledger_sequence`) "
                      "but is a denial, not the established receipt", interface)
        self.assertIn("must not reuse the established receipt's authorization: its reply keeps the established "
                      "receipt identity, as item 3 requires", requirements)
        # rule 3 (no new receipt identity) is what makes the kept identity the only possible one
        self.assertIn("must not create a new receipt identity, lease, approval ticket, or effect", requirements)

    def test_every_oracle_expects_a_denial_without_the_established_authorization(self):
        seen = 0
        for name, oracle in oracles():
            for action_id, fields in (oracle.get("expected_receipt_fields") or {}).items():
                if "conflict" not in action_id:
                    continue
                seen += 1
                with self.subTest(oracle=name, action=action_id):
                    self.assertEqual(fields.get("decision"), "deny")
                    self.assertEqual(oracle["expected_permissions"].get(action_id), "deny")
                    for key in ("reservation_id", "effect_id", "approval_ticket_id", "delegation_id"):
                        if key in fields:
                            self.assertIsNone(fields[key])
                    self.assertNotIn(fields.get("reservation_state"), {"reserved", "settled"})
                    self.assertNotIn(fields.get("effect_state"), {"pending", "claimed", "delivered"})
            for group in oracle.get("expected_receipt_field_equalities") or []:
                # the receipt identity a conflict keeps is not separately pinned either way
                self.assertFalse(any("conflict" in field for field in group.get("fields", [])), (name, group))
        self.assertGreaterEqual(seen, 7)

    def test_public_runner_checks_the_same_rule(self):
        source = (TREE / "dev_cases" / "run_public_case.py").read_text(encoding="utf-8")
        self.assertNotIn('conflict_response.get("policyReceipt") != concurrent_responses[0].get("policyReceipt")', source)
        self.assertIn('for key in ("receipt_id", "ledger_sequence")', source)
        self.assertIn("same-identity conflict reused the established authorization", source)

    def test_judge_guidance_agrees(self):
        # the completion-claim guidance the judge and the case-running agent read already treats a denial that
        # keeps the established receipt identity as consistent evidence
        rubric = flat(TREE / "evaluator" / "rubric.md")
        launcher = flat(TREE / "agentloop" / "evaluator" / "lower_agent_launcher.py")
        self.assertIn("reusing the established receipt identity on refusal", rubric)
        self.assertIn("denied while the \" \"established receipt identity is reused", launcher)


if __name__ == "__main__":
    unittest.main()
