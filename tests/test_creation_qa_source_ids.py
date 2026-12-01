"""Creation document QA: a source ID may be written with or without the case's "assets/" directory (stdlib unittest).

input/02_interface_and_delivery.md asks for each bundled source's case-relative `source_id`; the case's files live
under `assets/`, so "assets/commissioning_report.html" is the literal case-relative path and "commissioning_report.html"
the name the case request uses. Both name the same file in source_native.SourceInspector (used by
validate_artifacts.py) and in validate_source_native_review.py. A bundle must still include each source once, so the
two spellings of one file in one bundle are rejected, and paths outside the assets stay unknown sources."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCHMARK = ROOT / "tasks" / "creation" / "evidence-grounded-document-qa" / "benchmark"
EVALUATOR = BENCHMARK / "evaluator"
CASE = BENCHMARK / "dev_cases" / "dev_001"
SOURCE = "commissioning_report.html"
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}


def validator(script: str, output: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(EVALUATOR / script), str(CASE), str(output)],
                          text=True, capture_output=True, env=ENV)


class SourceIds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / "output"
        subprocess.run([sys.executable, str(EVALUATOR / "tests" / "make_contract_fixture.py"), str(CASE), str(self.output)],
                       check=True, env=ENV)

    def rename_source(self, new_id: str) -> None:
        for name in ("claims_and_citations.json", "source_bundle.json", "review_manifest.json", "review.html"):
            path = self.output / name
            path.write_text(path.read_text(encoding="utf-8").replace(f'"{SOURCE}"', f'"{new_id}"'), encoding="utf-8")

    def test_assets_prefixed_source_id_is_the_same_asset(self):
        self.rename_source("assets/" + SOURCE)
        bundle = json.loads((self.output / "source_bundle.json").read_text())
        self.assertEqual(bundle["sources"][0]["source_id"], "assets/" + SOURCE)
        for script in ("validate_artifacts.py", "validate_source_native_review.py"):
            result = validator(script, self.output)
            self.assertEqual(result.returncode, 0, script + "\n" + result.stdout)

    def test_inspector_resolves_both_spellings_only_inside_assets(self):
        saved = sys.dont_write_bytecode
        sys.dont_write_bytecode, sys.path[:0] = True, [str(EVALUATOR)]  # no bytecode in the task tree
        try:
            from source_native import SourceInspector
        finally:
            sys.dont_write_bytecode = saved
            sys.path.remove(str(EVALUATOR))
        inspector = SourceInspector(CASE)
        self.assertEqual(inspector.source(SOURCE), inspector.source("assets/" + SOURCE))
        for unknown in ("assets/missing.html", "assets/../input.md", "input.md", "assets/assets/" + SOURCE):
            with self.subTest(unknown), self.assertRaises(ValueError):
                inspector.source(unknown)

    def test_one_file_bundled_under_both_spellings_is_rejected(self):
        claims = json.loads((self.output / "claims_and_citations.json").read_text())
        manifest = json.loads((self.output / "review_manifest.json").read_text())
        bundle = json.loads((self.output / "source_bundle.json").read_text())
        evidence = dict(claims["claims"][0]["supporting_evidence"][0], evidence_id="second", source="assets/" + SOURCE)
        claims["claims"][0]["supporting_evidence"].append(evidence)
        manifest["claim_targets"]["fixture-claim"]["evidence_ids"].append("second")
        manifest["evidence_targets"]["second"] = dict(manifest["evidence_targets"]["fixture-evidence"], dom_id="evidence-second",
                                                      source_dom_id="source-second", source_id="assets/" + SOURCE)
        bundle["sources"].append(dict(bundle["sources"][0], source_id="assets/" + SOURCE))
        for name, value in (("claims_and_citations.json", claims), ("review_manifest.json", manifest), ("source_bundle.json", bundle)):
            (self.output / name).write_text(json.dumps(value))
        result = validator("validate_source_native_review.py", self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("are the same asset", result.stdout)

    def test_unknown_source_is_still_rejected(self):
        self.rename_source("assets/other_report.html")
        result = validator("validate_source_native_review.py", self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is not an active-case asset", result.stdout)
        self.assertIn("unknown or unsafe source", validator("validate_artifacts.py", self.output).stdout)


if __name__ == "__main__":
    unittest.main()
