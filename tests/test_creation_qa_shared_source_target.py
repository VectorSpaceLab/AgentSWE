"""Creation document QA: evidence that cites the same native target may share one source-target element (stdlib
unittest).

input/02_interface_and_delivery.md gives each evidence target a `source_dom_id` and asks the source-target element to
carry matching data-source-id, data-source-sha256 and data-native-locator attributes; it does not ask for one element
per evidence. validate_source_native_review.py rejected any manifest DOM ID used twice, so evidence citing the same
source with an identical locator could not share the one element that shows that target. Such sharing is now
accepted (the interface text says so explicitly); a source_dom_id shared by different source/hash/locator values, a
claim or evidence dom_id used twice, and a dom_id that is also a source target are still rejected."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASK = ROOT / "tasks" / "creation" / "evidence-grounded-document-qa"
EVALUATOR = TASK / "benchmark" / "evaluator"
CASE = EVALUATOR.parent / "dev_cases" / "dev_001"
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
REUSE = "manifest DOM target IDs must be globally unique"


class SharedSourceTarget(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / "output"
        subprocess.run([sys.executable, str(EVALUATOR / "tests" / "make_contract_fixture.py"), str(CASE), str(self.output)],
                       check=True, env=ENV)
        self.claims = json.loads((self.output / "claims_and_citations.json").read_text())
        self.manifest = json.loads((self.output / "review_manifest.json").read_text())
        # A second piece of evidence for the same claim, citing the same source passage.
        first = self.claims["claims"][0]["supporting_evidence"][0]
        self.claims["claims"][0]["supporting_evidence"].append(dict(first, evidence_id="second"))
        self.manifest["claim_targets"]["fixture-claim"]["evidence_ids"].append("second")
        self.manifest["evidence_targets"]["second"] = dict(self.manifest["evidence_targets"]["fixture-evidence"],
                                                           dom_id="evidence-second")

    def validate(self) -> subprocess.CompletedProcess:
        (self.output / "claims_and_citations.json").write_text(json.dumps(self.claims))
        (self.output / "review_manifest.json").write_text(json.dumps(self.manifest))
        return subprocess.run([sys.executable, str(EVALUATOR / "validate_source_native_review.py"), str(CASE), str(self.output)],
                              text=True, capture_output=True, env=ENV)

    def test_identical_native_target_may_share_a_source_element(self):
        self.assertEqual(self.manifest["evidence_targets"]["second"]["source_dom_id"],
                         self.manifest["evidence_targets"]["fixture-evidence"]["source_dom_id"])
        result = self.validate()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_different_native_targets_cannot_share_a_source_element(self):
        locator = dict(self.manifest["evidence_targets"]["second"]["native_locator"])
        locator["byte_end"] -= 1
        self.claims["claims"][0]["supporting_evidence"][1]["locator"] = locator
        self.manifest["evidence_targets"]["second"]["native_locator"] = locator
        result = self.validate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(REUSE, result.stdout)

    def test_claim_and_evidence_elements_stay_unique(self):
        cases = {
            "evidence dom_id reused": ("evidence_targets", "second", "dom_id", "evidence-fixture-evidence"),
            "claim dom_id is a source target": ("claim_targets", "fixture-claim", "dom_id", "source-fixture-evidence"),
            "evidence dom_id is a source target": ("evidence_targets", "second", "dom_id", "source-fixture-evidence"),
        }
        for name, (bucket, key, field, value) in cases.items():
            with self.subTest(name):
                saved = self.manifest[bucket][key][field]
                self.manifest[bucket][key][field] = value
                try:
                    result = self.validate()
                finally:
                    self.manifest[bucket][key][field] = saved
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(REUSE, result.stdout)

    def test_builder_text_states_the_sharing_rule(self):
        sentence = "may share one source-target element and its `source_dom_id`"
        for package in ("benchmark", "builder_package"):
            text = (TASK / package / "input" / "02_interface_and_delivery.md").read_text(encoding="utf-8")
            self.assertIn(sentence, text, package)


if __name__ == "__main__":
    unittest.main()
