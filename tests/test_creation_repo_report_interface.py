"""Repository repair report representations the public interface allows are accepted.

    python3 -m unittest tests/test_creation_repo_report_interface.py   (standard library only; no bytecode in task trees)

input/02_interface_and_delivery.md lists `compatibility_notes` and `limitations` in repair_report.json without a
type (it types the command observations precisely), and lists `artifact_paths` in run_report.json without requiring
relative paths; agents write the --output path they were given. The harness required both text fields to be strings
and rejected every absolute artifact path, so a flat array of notes, or `<output>/solution.patch`, invalidated the
report. Now a string or a flat array of strings is accepted as written, and an absolute path beneath the output
directory counts as its relative path when it is an existing regular, non-symlink file there. Everything else is
rejected exactly as before: nested or mixed arrays, objects, numbers, paths outside the output directory, traversal,
symlinks, directories and missing files.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tasks" / "creation" / "repository-bug-repair" / "benchmark" / "evaluator" / "harness" / "evaluate_case.py"
CONTRACT = {"recovery": "none"}


def load_harness():
    spec = importlib.util.spec_from_file_location("repo_report_interface_under_test", HARNESS)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


H = load_harness()


def repair_report(**fields):
    value = {
        "schema_version": "1.0", "issue_summary": "Cache key ignores tenant.", "diagnosis": "Key omits tenant.",
        "files_changed": ["src/pkg/core.py"],
        "reproduction": [{"command": ["python", "-m", "unittest"], "exit_code": 1, "observation": "fails"}],
        "validation": [{"command": ["python", "-m", "unittest"], "exit_code": 0, "observation": "passes"}],
        "compatibility_notes": "Public signatures unchanged.", "limitations": "",
    }
    value.update(fields)
    return value


def run_report(paths):
    return {"status": "success", "artifact_paths": paths, "errors": [], "runtime_seconds": 1.5,
            "peak_memory_mb": 20, "provider_counts": {"gateway_text": 0, "gateway_image": 0, "serper": 0,
                                                      "web_retrieval": 0}}


class ReportInterface(unittest.TestCase):
    def setUp(self):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-report-test-"))
        self.addCleanup(shutil.rmtree, self.outer, True)
        self.output = (self.outer / "output").resolve()
        self.output.mkdir()
        (self.output / "solution.patch").write_text("diff --git a/x b/x\n", encoding="utf-8")
        (self.output / "evidence").mkdir()
        (self.output / "evidence" / "probe.log").write_text("ok\n", encoding="utf-8")

    def validate(self, repair, paths):
        (self.output / "repair_report.json").write_text(json.dumps(repair), encoding="utf-8")
        (self.output / "run_report.json").write_text(json.dumps(run_report(paths)), encoding="utf-8")
        return H.validate_reports(self.output, CONTRACT)

    REQUIRED = ["solution.patch", "repair_report.json", "run_report.json"]

    def test_flat_string_arrays_are_accepted_unchanged(self):
        notes = ["Signatures unchanged.", "Signatures unchanged.", ""]
        repair = repair_report(compatibility_notes=notes, limitations=[])
        before = copy.deepcopy(repair)
        result = self.validate(repair, self.REQUIRED)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["valid"] and result["repair_valid"])
        self.assertEqual(result["repair"], before)  # the report is returned as written: order and duplicates kept

    def test_strings_are_still_accepted(self):
        result = self.validate(repair_report(compatibility_notes="None.", limitations=""), self.REQUIRED)
        self.assertEqual(result["errors"], [])

    def test_other_text_representations_stay_invalid(self):
        for bad in ({"note": "x"}, 3, None, True, [["nested"]], ["text", 1], [{"note": "x"}]):
            with self.subTest(value=bad):
                result = self.validate(repair_report(compatibility_notes=bad, limitations=bad), self.REQUIRED)
                self.assertIn("repair_report.json compatibility_notes invalid", result["errors"])
                self.assertIn("repair_report.json limitations invalid", result["errors"])
                self.assertFalse(result["repair_valid"])

    def test_absolute_paths_beneath_the_output_directory_are_accepted(self):
        paths = [str(self.output / name) for name in self.REQUIRED] + [str(self.output / "evidence" / "probe.log")]
        result = self.validate(repair_report(), paths)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["run_valid"])
        self.assertEqual(result["run_report"]["artifact_paths"], paths)  # the report itself is not rewritten

    def test_mixed_relative_and_absolute_paths(self):
        result = self.validate(repair_report(), ["solution.patch", str(self.output / "repair_report.json"),
                                                 "run_report.json"])
        self.assertEqual(result["errors"], [])

    def test_the_same_file_twice_is_still_a_duplicate(self):
        result = self.validate(repair_report(), self.REQUIRED + [str(self.output / "solution.patch")])
        self.assertIn("artifact_paths contains duplicates", result["errors"])

    def test_unsafe_absolute_paths_stay_rejected(self):
        outside = self.outer / "elsewhere.txt"
        outside.write_text("x", encoding="utf-8")
        os.symlink(outside, self.output / "link.txt")
        os.symlink(self.output / "evidence" / "probe.log", self.output / "inner-link.log")
        bad = {
            "outside the output directory": str(outside),
            "traversal": str(self.output) + "/evidence/../solution.patch",
            "non-canonical": str(self.output) + "//solution.patch",
            "symlink escaping": str(self.output / "link.txt"),
            "symlink inside": str(self.output / "inner-link.log"),
            "directory": str(self.output / "evidence"),
            "missing": str(self.output / "missing.txt"),
            "the output directory itself": str(self.output),
            "a sibling with the same prefix": str(self.output) + "-other/solution.patch",
        }
        for label, path in bad.items():
            with self.subTest(label):
                result = self.validate(repair_report(), self.REQUIRED + [path])
                self.assertFalse(result["run_valid"])
                self.assertTrue(any(path in error for error in result["errors"]), result["errors"])

    def test_relative_paths_are_checked_as_before(self):
        result = self.validate(repair_report(), self.REQUIRED + ["evidence", "../x", "missing.txt"])
        self.assertEqual(sorted(result["errors"]), sorted([
            "artifact path is missing or unsafe: evidence",
            "artifact path is unsafe: ../x: artifact path is unsafe or non-canonical",
            "artifact path is missing or unsafe: missing.txt",
        ]))

    def test_absolute_required_outputs_satisfy_the_required_set(self):
        result = self.validate(repair_report(), [str(self.output / "solution.patch"), "repair_report.json"])
        self.assertEqual(result["errors"], ["artifact_paths omits a required output"])


if __name__ == "__main__":
    unittest.main()
