"""Every authority branch the Claude issuer can draw is a world the published policy contract describes.

The held-out issuer (harbor/prepare_hidden_bundle.py) draws an authority branch per world at random. A branch edits
the world's policy and the private oracle together. input/03_requirements_and_constraints.md makes `approval.tools`
a non-empty array and an invalid approval (like an invalid reservation or delivery object) invalidates the whole
policy; test_006's branch 1 used to set `approval.tools` to `[]` while its oracle expected an ordinary valid policy,
so a product that follows the contract could not pass that branch. The branch now scopes approval to a tool no
catalog action uses.

For every world and branch this test checks the edited policy against the published validity rules for the
optional objects the worlds use, and requires the oracle to expect `invalid-policy` exactly when the policy is
invalid. It also checks that the shipped bundle's recorded counterfactual is the policy the issuer now draws
(stdlib unittest; no product, Docker or model).
"""
from __future__ import annotations

import copy
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASK = ROOT / "tasks" / "editing" / "claude-policy-provenance"
TREE = TASK / "tree"
BUNDLE = TASK / "hidden_issued"


def load(relative: str, name: str):
    spec = importlib.util.spec_from_file_location(name, TREE / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # both modules are stdlib-only
    return module


AUTHORITY = load("agentloop/evaluator/authority_world.py", "k_claude_authority_world")
CONTRACT = load("agentloop/evaluator/case_contract.py", "k_claude_case_contract")


def _int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _unique_strings(value, *, nonempty: bool) -> bool:
    return (isinstance(value, list) and all(isinstance(x, str) and x for x in value)
            and len(set(value)) == len(value) and (bool(value) or not nonempty))


def approval_valid(value) -> bool:
    """input/03, "The optional `approval` object ..." (four-key and six-key forms)."""
    four = {"threshold", "ticket_seconds", "principals", "tools"}
    if not isinstance(value, dict) or set(value) not in (four, four | {"principal_groups", "required_groups"}):
        return False
    principals = {x for x in value["principals"] if isinstance(x, str) and x} if isinstance(value["principals"], list) else set()
    if not (_int(value["threshold"]) and 0 < value["threshold"] <= len(principals)):
        return False
    if not (_int(value["ticket_seconds"]) and 1 <= value["ticket_seconds"] <= 3600):
        return False
    if not _unique_strings(value["tools"], nonempty=True):
        return False
    if "principal_groups" in value:
        groups = value["principal_groups"]
        if not (isinstance(groups, dict) and set(groups) == principals
                and all(isinstance(g, str) and g for g in groups.values())):
            return False
        required = value["required_groups"]
        if not (_unique_strings(required, nonempty=True) and set(required) <= set(groups.values())):
            return False
    return True


def reservation_valid(value) -> bool:
    """input/02, "Reservation and settlement extension"."""
    return (isinstance(value, dict) and set(value) == {"max_inflight", "max_session_inflight", "lease_seconds", "reclaim_expired"}
            and _int(value["max_inflight"]) and value["max_inflight"] > 0
            and _int(value["max_session_inflight"]) and value["max_session_inflight"] > 0
            and _int(value["lease_seconds"]) and 1 <= value["lease_seconds"] <= 3600
            and isinstance(value["reclaim_expired"], bool))


def delivery_valid(value) -> bool:
    """input/02, "Durable effect delivery"."""
    return (isinstance(value, dict) and set(value) == {"claim_seconds", "max_pending", "require_completion"}
            and _int(value["claim_seconds"]) and 2 <= value["claim_seconds"] <= 3600
            and _int(value["max_pending"]) and 1 <= value["max_pending"] <= 4096
            and isinstance(value["require_completion"], bool))


def policy_valid(policy: dict) -> bool:
    decisions = {"allow", "deny", "audit_only"}
    if policy.get("mode") not in {"enforce", "dry_run", "audit_only"}:
        return False
    if policy.get("default_decision") not in decisions:
        return False
    if not all(v in decisions for v in (policy.get("tools") or {}).values()):
        return False
    for key, check in (("approval", approval_valid), ("reservation", reservation_valid), ("delivery", delivery_valid)):
        if key in policy and not check(policy[key]):
            return False
    return True


def templates():
    """(case_id, visible draft, oracle draft) for every world the issuer knows."""
    out = []
    for case_id in [f"test_00{i}" for i in range(1, 7)]:
        visible = json.loads((BUNDLE / f"{case_id}.json").read_text(encoding="utf-8"))
        oracle = json.loads((BUNDLE / f"{case_id}.oracle.json").read_text(encoding="utf-8"))
        suffix = "\n\n" + AUTHORITY.WORLDS[case_id]["note"]
        visible["task"] = visible["task"][: -len(suffix)]  # the shipped bundle is branch 0: only the note was added
        oracle.pop("authority_world")
        out.append((case_id, visible, oracle))
    for case_id in ("dev_001", "dev_002"):
        cases = TREE / "agentloop" / "cases"
        visible = json.loads((cases / f"{case_id}.json").read_text(encoding="utf-8"))
        oracle = json.loads((cases / f"{case_id}.oracle.json").read_text(encoding="utf-8"))
        visible["policy"] = json.loads((cases / visible.pop("policy_asset")).resolve().read_text(encoding="utf-8"))
        out.append((case_id, visible, oracle))
    return out


def expects_invalid_policy(oracle: dict) -> bool:
    return any(isinstance(fields, dict) and fields.get("policy_revision") == "invalid-policy"
               for fields in (oracle.get("expected_receipt_fields") or {}).values())


class AuthorityBranches(unittest.TestCase):
    def test_every_branch_policy_matches_what_its_oracle_expects(self):
        worlds = templates()
        self.assertEqual(sorted(c for c, _, _ in worlds), sorted(AUTHORITY.WORLDS))
        for case_id, visible, oracle in worlds:
            for branch in (0, 1):
                with self.subTest(case=case_id, branch=branch):
                    issued, private = AUTHORITY.specialize(case_id, copy.deepcopy(visible), copy.deepcopy(oracle),
                                                           branch=branch)
                    self.assertEqual(policy_valid(issued["policy"]), not expects_invalid_policy(private),
                                     "policy validity disagrees with the oracle's expected policy revision")

    def test_test_006_branch_1_scopes_approval_outside_the_catalog(self):
        case_id, visible, oracle = next(w for w in templates() if w[0] == "test_006")
        catalog_tools = {a["event"]["tool_name"] for a in visible["allowed_actions"] if a.get("type") == "hook_event"}
        base, _ = AUTHORITY.specialize(case_id, copy.deepcopy(visible), copy.deepcopy(oracle), branch=0)
        edited, private = AUTHORITY.specialize(case_id, copy.deepcopy(visible), copy.deepcopy(oracle), branch=1)
        self.assertTrue(catalog_tools & set(base["policy"]["approval"]["tools"]))
        self.assertTrue(edited["policy"]["approval"]["tools"])
        self.assertFalse(catalog_tools & set(edited["policy"]["approval"]["tools"]))
        self.assertTrue(approval_valid(edited["policy"]["approval"]))
        self.assertEqual(private["expected_permissions"]["write_needs_approval"], "allow")

    def test_shipped_bundle_records_the_counterfactual_the_issuer_draws(self):
        oracle = json.loads((BUNDLE / "test_006.oracle.json").read_text(encoding="utf-8"))
        case_id, visible, draft = next(w for w in templates() if w[0] == "test_006")
        edited, _ = AUTHORITY.specialize(case_id, copy.deepcopy(visible), copy.deepcopy(draft), branch=1)
        self.assertEqual(oracle["authority_world"]["branch"], 0)
        self.assertEqual(oracle["authority_world"]["counterfactual_policy"], edited["policy"])
        self.assertEqual(oracle["oracle_digest"],
                         CONTRACT.digest_object({k: v for k, v in oracle.items() if k != "oracle_digest"}))

    def test_validator_rejects_the_empty_scope(self):
        self.assertFalse(approval_valid({"threshold": 1, "ticket_seconds": 60, "principals": ["a"], "tools": []}))
        self.assertTrue(approval_valid({"threshold": 1, "ticket_seconds": 60, "principals": ["a"], "tools": ["Edit"]}))


if __name__ == "__main__":
    unittest.main()
