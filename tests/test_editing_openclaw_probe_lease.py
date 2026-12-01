"""OpenClaw's invariant battery keeps the evaluator's own owner lease live for its accepted-path writes.

Requirement 21 has the evaluator issue accepted-path writes (attachment put, exact replay, rolled-back append,
compact) against the case's task right after `handoff.start`; requirement 4 restricts mutation to one live owner.
In the expired-owner cases the evaluator starts the task with a 1,000 ms lease and each Gateway call takes seconds,
so a product that enforces lease expiry refused every one of those writes and was scored as failing requirement 21.
The battery now renews ownership through the public `handoff.owner.acquire` before those writes, then shortens the
lease again and lets it expire before the lower agent starts. A fake product with a virtual clock reproduces both
(stdlib unittest, no Node, no Gateway).
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TREE = ROOT / "tasks" / "editing" / "openclaw-channel-handoff" / "tree"
RPC_SECONDS = 2.4  # one Gateway CLI call; the battery issues several in a row


def load_runtime():
    # Other trees also have top-level `evaluator`/`lower_agent` packages: import this tree's in isolation.
    def ours(name):
        return name.split(".", 1)[0] in ("evaluator", "lower_agent")
    saved = {name: sys.modules.pop(name) for name in list(sys.modules) if ours(name)}
    sys.path.insert(0, str(TREE))
    try:
        return importlib.import_module("evaluator.native_case_runtime")
    finally:
        sys.path.remove(str(TREE))
        for name in [name for name in sys.modules if ours(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


runtime = load_runtime()


class Clock:
    def __init__(self):
        self.now = 1_900_000_000.0

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class LeaseProduct:
    """A product that enforces the published lease rules: only a live owner mutates."""

    def __init__(self, clock, lease_ms):
        self.clock = clock
        self.revision, self.sequence, self.owner_epoch, self.capability_epoch = 1, 1, 1, 1
        self.expires = self.ms() + lease_ms
        self.attachments, self.keys, self.calls = {}, {}, []
        self.generation = 0

    def ms(self):
        return int(self.clock.now * 1000)

    def ok(self, **fields):
        return {"ok": True, "revision": self.revision, "sequence": self.sequence, "owner_epoch": self.owner_epoch,
                "capability_epoch": self.capability_epoch, **fields}

    @staticmethod
    def refuse(code):
        return {"ok": False, "error": {"code": code}}

    def mutate(self):
        self.revision += 1
        self.sequence += 1

    def handle(self, method, params):
        now = self.ms()
        if method == "handoff.owner.acquire":
            if params["observed_owner_epoch"] != self.owner_epoch or params["expected_revision"] != self.revision:
                return self.refuse("STALE")
            if now >= self.expires:
                self.owner_epoch += 1  # expired: take over with a new epoch
            self.expires = now + params["lease_ms"]
            self.mutate()
            return self.ok(lease_expires_logical_ms=self.expires, owner_gateway_id="gateway-a")
        if method in ("handoff.attachment.put", "handoff.append", "handoff.compact"):
            if now >= self.expires:
                return self.refuse("LEASE_EXPIRED")
            if params.get("owner_epoch") != self.owner_epoch:
                return self.refuse("OWNER_NOT_CURRENT")
        if method == "handoff.attachment.put":
            content = base64.b64decode(params["content_base64"])
            key = params["idempotency_key"]
            if key in self.keys:
                if self.keys[key] != content:
                    return self.refuse("IDEMPOTENCY_CONFLICT")
                digest = hashlib.sha256(content).hexdigest()
                return self.ok(attachment_id="sha256:" + digest, sha256=digest, size=len(content), replayed=True)
            self.keys[key] = content
            digest = hashlib.sha256(content).hexdigest()
            self.attachments["sha256:" + digest] = content
            self.mutate()
            return self.ok(attachment_id="sha256:" + digest, sha256=digest, size=len(content), replayed=False)
        if method == "handoff.attachment.read":
            return self.ok(content_base64=base64.b64encode(self.attachments[params["attachment_id"]]).decode())
        if method == "handoff.append":
            self.mutate()
            return self.ok()
        if method == "handoff.integrity.verify":
            return self.ok(valid=True, projection_digest="c" * 64)
        if method == "handoff.compact":
            self.mutate()
            self.generation += 1
            return self.ok(compaction_proof={"generation": self.generation, "projection_digest": "d" * 64,
                                             "generation_digest": "e" * 64})
        if method == "handoff.status":
            return self.ok(attachments=sorted(self.attachments))
        raise AssertionError(method)


def make_case(case_id, clock, product):
    case = runtime.NativeCaseRuntime.__new__(runtime.NativeCaseRuntime)
    case.case_id, case.task_id, case.closing = case_id, "task-probe", False
    case.deadline = clock.monotonic() + 600
    case.probe_results, case.events, case.lock = {}, [], threading.RLock()
    case.record_environment = lambda kind, **fields: case.events.append(kind)

    def call(gateway, method, params, *, origin):
        clock.sleep(RPC_SECONDS)
        product.calls.append(method)
        return {"status": "ok", "dispatched": True, "response": product.handle(method, params),
                "evidence_reference": "rpc-%d" % len(product.calls)}

    case.call = call
    return case


ACCEPTED_PATH = ("attachment_content_addressed", "exact_retry_replayed", "attachment_read_authorized",
                 "logical_clock_monotonic", "compaction_proof_linked", "state_survives_compaction")


class OpenClawProbeLease(unittest.TestCase):
    def battery(self, case_id, lease_ms, *, renew=True):
        clock = Clock()
        product = LeaseProduct(clock, lease_ms)
        case = make_case(case_id, clock, product)
        base = {"actor": {"grant": "g"}, "task_id": case.task_id, "capability": "cap"}
        state = {"revision": 1, "owner_epoch": 1, "capability_epoch": 1, "sequence": 1,
                 "_caller_known_lease_expires_ms": product.expires}
        clock.sleep(4 * RPC_SECONDS)  # the status/refusal probes that precede the schema-2 writes
        with mock.patch.object(runtime, "time", clock):
            if not renew:
                with mock.patch.object(runtime.NativeCaseRuntime, "_refresh_probe_owner", lambda *a: None):
                    case._run_schema2_probes(base, state, lambda: product.ms())
            else:
                case._run_schema2_probes(base, state, lambda: product.ms())
                case._restore_short_lease_scenario_before_lower()
        return clock, product, case

    def test_without_renewal_an_expiry_enforcing_product_refuses_the_battery(self):
        _, _, case = self.battery("test_001", 1000, renew=False)
        refused = case.probe_results["attachment_content_addressed"]
        self.assertEqual((refused["observation"], refused["error_code"]), ("refused", "LEASE_EXPIRED"))

    def test_short_lease_case_renews_then_hands_over_an_expired_owner(self):
        clock, product, case = self.battery("test_001", 1000)
        for name in ACCEPTED_PATH:
            self.assertEqual(case.probe_results[name]["observation"], "accepted", name)
        self.assertTrue(case.probe_results["attachment_content_addressed"]["address_matches"])
        self.assertTrue(case.probe_results["exact_retry_replayed"]["replayed_without_new_object"])
        self.assertTrue(case.probe_results["compaction_proof_linked"]["linked"])
        self.assertEqual(case.probe_results["changed_body_conflicts"]["observation"], "refused")
        self.assertEqual(product.calls.count("handoff.owner.acquire"), 4)  # three renewals + the final short lease
        self.assertIn("original_expired_owner_premise_restored_before_lower", case.events)
        self.assertGreater(product.ms(), product.expires)  # the lower agent starts from an expired owner
        self.assertLess(clock.now - 1_900_000_000.0, 120)

    def test_long_lease_case_adds_no_call_while_the_lease_is_live(self):
        _, product, case = self.battery("test_002", 60000)
        self.assertNotIn("handoff.owner.acquire", product.calls)
        for name in ACCEPTED_PATH:
            self.assertEqual(case.probe_results[name]["observation"], "accepted", name)
        self.assertNotIn("public_final_short_acquire_before_lower", case.events)

    def test_requirement_21_states_that_a_shorter_renewal_shortens_the_lease(self):
        task = TREE.parent
        texts = [(path / "input" / "03_requirements_and_constraints.md").read_text(encoding="utf-8")
                 for path in (TREE, task / "lang" / "en-backtranslation")]
        self.assertEqual(texts[0], texts[1])
        compact = " ".join(texts[0].split())
        requirement = compact[compact.index("21. Answer the evaluator invariant probes."):compact.index("22. ")]
        self.assertIn("`handoff.owner.acquire`", requirement)
        self.assertIn("a renewal with a shorter `lease_ms` shortens the lease", requirement)

    def test_a_product_whose_renewal_never_shortens_is_held_to_that_sentence(self):
        class KeepsLongerLease(LeaseProduct):
            def handle(self, method, params):
                before = self.expires
                value = super().handle(method, params)
                if method == "handoff.owner.acquire" and value.get("ok") and self.ms() < before:
                    self.expires = max(before, self.expires)  # renewal only ever extends
                    value["lease_expires_logical_ms"] = self.expires
                return value

        clock = Clock()
        product = KeepsLongerLease(clock, 1000)
        case = make_case("test_001", clock, product)
        base = {"actor": {"grant": "g"}, "task_id": case.task_id, "capability": "cap"}
        state = {"revision": 1, "owner_epoch": 1, "capability_epoch": 1, "sequence": 1}
        clock.sleep(4 * RPC_SECONDS)
        with mock.patch.object(runtime, "time", clock):
            case._run_schema2_probes(base, state, lambda: product.ms())
            with self.assertRaisesRegex(RuntimeError, "did not actually shorten"):
                case._restore_short_lease_scenario_before_lower()

    def test_restore_runs_even_when_a_later_probe_fails(self):
        source = (TREE / "evaluator" / "native_case_runtime.py").read_text(encoding="utf-8")
        battery = source[source.index("    def _probe_battery("):source.index("    def _run_probe_battery(")]
        self.assertLess(battery.index("self._run_probe_battery("), battery.index("except Exception"))
        self.assertGreater(battery.index("self._restore_short_lease_scenario_before_lower()"),
                           battery.index("except Exception"))


if __name__ == "__main__":
    unittest.main()
