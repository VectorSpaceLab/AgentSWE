"""Schema-guided web extraction: a source's content SHA-256 is accepted under `content_sha256` or `sha256`.

The public interface (input/02_interface_and_delivery.md) requires every evidence source to carry its content
SHA-256 when locally available, and the hash is required in the supplied local cases, but it does not name the JSON
key. The validator used to read only `content_sha256`, so a bundle that declared the correct digest as `sha256`
failed every source with source_hash_mismatch. It now reads `content_sha256` when present and `sha256` otherwise;
two keys with different values, a wrong digest and a missing digest are still rejected.

    python3 -m unittest tests/test_creation_schema_source_hash.py   (standard library; no browser, no bytecode)

The validator runs in-process on evaluator-built reference bundles; its trusted browser replay (which needs Chromium)
is replaced by a stub, as the hash rule does not depend on it.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BENCHMARK = ROOT / "tasks" / "creation" / "schema-guided-web-extraction" / "benchmark"
EVALUATOR = BENCHMARK / "evaluator"
SIBLINGS = ("case_truth", "trusted_evidence", "workflow_browser", "locator_reference_adapter", "make_reference_bundle")


@contextlib.contextmanager
def evaluator_modules():
    """Import the evaluator's sibling modules from its directory; leave sys.path and sys.modules as they were."""
    saved_path, saved_modules, saved_flag = list(sys.path), dict(sys.modules), sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    for name in SIBLINGS:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(EVALUATOR))
    try:
        import workflow_browser
        workflow_browser.verify = lambda *args, **kwargs: {"valid": True, "evaluation_state": "scoreable", "snapshots": []}
        yield
    finally:
        sys.path[:] = saved_path
        for name in set(sys.modules) - set(saved_modules):
            sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        sys.dont_write_bytecode = saved_flag


def build_reference(case_dir: Path, output: Path) -> None:
    with evaluator_modules():
        import make_reference_bundle
        make_reference_bundle.build(case_dir, output)


def validate(case_dir: Path, output: Path, result: Path) -> dict:
    with evaluator_modules():
        spec = importlib.util.spec_from_file_location("schema_validate_case_under_test", EVALUATOR / "validate_case.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        argv = ["validate_case.py", "--case-dir", str(case_dir), "--output-dir", str(output), "--result", str(result)]
        with mock.patch.object(sys, "argv", argv):
            module.main()
    return json.loads(result.read_text(encoding="utf-8"))


class SourceHashKey(unittest.TestCase):
    CASE = BENCHMARK / "dev_cases" / "dev_001"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="schema-source-hash-")
        cls.reference = Path(cls.tmp.name) / "reference"
        build_reference(cls.CASE, cls.reference)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def bundle(self, name: str, mutate) -> Path:
        output = Path(self.tmp.name) / name
        shutil.copytree(self.reference, output)
        path = output / "evidence.json"
        evidence = json.loads(path.read_text(encoding="utf-8"))
        mutate(evidence["sources"])
        path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        return output

    def run_case(self, name: str, mutate) -> dict:
        return validate(self.CASE, self.bundle(name, mutate), Path(self.tmp.name) / f"{name}.json")

    def test_reference_bundle_is_valid(self):
        result = validate(self.CASE, self.reference, Path(self.tmp.name) / "reference.json")
        self.assertEqual(result["errors"], [])

    def test_sha256_key_is_accepted(self):
        def rename(sources):
            for source in sources:
                source["sha256"] = source.pop("content_sha256")
        result = self.run_case("sha256-key", rename)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["valid"])

    def test_wrong_conflicting_and_missing_hashes_are_rejected(self):
        wrong = "0" * 64

        def mutate(sources):
            sources[0]["sha256"] = sources[0].pop("content_sha256")          # alias, correct: accepted
            sources[1]["sha256"] = sources[1]["content_sha256"]               # both keys, same value: accepted
            sources[2]["sha256"] = wrong                                      # both keys, different values
            sources[3]["sha256"] = sources[3].pop("content_sha256")           # both keys, the canonical one wrong
            sources[3]["content_sha256"] = wrong
            sources[4].pop("content_sha256"); sources[4]["sha256"] = wrong   # alias, wrong digest
            sources[5].pop("content_sha256")                                  # no digest at all
        result = self.run_case("mixed", mutate)
        evidence = json.loads((Path(self.tmp.name) / "mixed" / "evidence.json").read_text(encoding="utf-8"))
        ids = [source["source_id"] for source in evidence["sources"]]
        expected = {f"source_hash_mismatch:{sid}" for sid in ids[2:6]}
        self.assertEqual(set(result["errors"]), expected)


if __name__ == "__main__":
    unittest.main()
