"""A symlink in Repository repair scratch state beneath --output is removed, not fatal.

    python3 -m unittest tests/test_creation_repo_output_scratch_links.py   (standard library only; no bytecode in task trees)

input/02_interface_and_delivery.md requires all worktrees, probes and case caches to remain under --output and forbids
symlinks in solution.patch; input/04_resources.md repeats that worktrees, probes and temporary case state go beneath
--output. Nothing forbids a symlink in that scratch state, yet the Candidate runner failed the whole case for any
symlink anywhere in the output tree (apart from top-level dot directories), for example one left by a focused risk
probe of a symlink-escape bug. The runner still deletes every symlink and special object before the output is
archived, so none is ever followed; it now voids the case only when the entry is the output root, a required output,
an artifact listed in run_report.json, or a directory on the way to one. The others are recorded as
removed_scratch_entries.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tasks" / "creation" / "repository-bug-repair" / "adapter" / "task-template" / "solution" / "run_candidate.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("repo_run_candidate_under_test", RUNNER)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


R = load_runner()


class ScratchLinks(unittest.TestCase):
    def setUp(self):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-output-links-")).resolve()
        self.addCleanup(shutil.rmtree, self.outer, True)
        self.output = self.outer / "output"
        self.output.mkdir()
        self.target = self.outer / "outside.bin"
        self.target.write_bytes(b"outside")
        for name in ("solution.patch", "repair_report.json"):
            (self.output / name).write_text("{}\n", encoding="utf-8")
        (self.output / "evidence").mkdir()
        (self.output / "evidence" / "probe.log").write_text("ok\n", encoding="utf-8")
        self.listed(["solution.patch", "repair_report.json", "run_report.json", "evidence/probe.log"])

    def listed(self, paths):
        (self.output / "run_report.json").write_text(json.dumps({"artifact_paths": paths}), encoding="utf-8")

    def probe_link(self):
        store = self.output / "work" / "risk-probes" / "escape" / "store"
        store.mkdir(parents=True)
        os.symlink(self.target, store / "link.bin")
        return "work/risk-probes/escape/store/link.bin"

    def test_probe_link_is_scratch(self):
        link = self.probe_link()
        self.assertEqual(R.unsafe_output_entries(self.output), [])
        self.assertEqual(R.scratch_output_entries(self.output), [link])

    def test_sanitize_removes_scratch_links_without_voiding(self):
        link = self.probe_link()
        leak, unsafe, scratch = R.sanitize_output(self.output, ())
        self.assertEqual((leak, unsafe, scratch), (False, [], [link]))
        self.assertFalse(os.path.lexists(self.output / link))
        self.assertTrue(self.target.is_file())  # the link was deleted, never followed
        self.assertFalse((self.output / ".agentswe_security_violation.json").exists())

    def test_required_output_link_still_voids(self):
        (self.output / "solution.patch").unlink()
        os.symlink(self.target, self.output / "solution.patch")
        self.assertEqual(R.unsafe_output_entries(self.output), ["solution.patch"])
        leak, unsafe, scratch = R.sanitize_output(self.output, ())
        self.assertEqual((unsafe, scratch), (["solution.patch"], []))
        marker = json.loads((self.output / ".agentswe_security_violation.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["unsafe_output_entries"], ["solution.patch"])

    def test_unlisted_migration_report_link_still_voids(self):
        os.symlink(self.target, self.output / "migration_report.json")
        self.assertEqual(R.unsafe_output_entries(self.output), ["migration_report.json"])

    def test_listed_artifact_link_still_voids(self):
        os.symlink(self.target, self.output / "evidence" / "extra.log")
        self.listed(["solution.patch", "evidence/extra.log"])
        self.assertEqual(R.unsafe_output_entries(self.output), ["evidence/extra.log"])

    def test_absolute_listed_artifact_link_still_voids(self):
        os.symlink(self.target, self.output / "evidence" / "extra.log")
        self.listed([str(self.output / "evidence" / "extra.log")])
        self.assertEqual(R.unsafe_output_entries(self.output), ["evidence/extra.log"])

    def test_linked_directory_on_the_way_to_a_listed_artifact_voids(self):
        elsewhere = self.outer / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "probe.log").write_text("x", encoding="utf-8")
        os.symlink(elsewhere, self.output / "reports")
        self.listed(["reports/probe.log"])
        self.assertEqual(R.unsafe_output_entries(self.output), ["reports"])

    def test_symlinked_run_report_voids_and_is_not_read(self):
        (self.output / "run_report.json").unlink()
        listing = self.outer / "listing.json"
        listing.write_text(json.dumps({"artifact_paths": ["work/risk-probes/escape/store/link.bin"]}), encoding="utf-8")
        os.symlink(listing, self.output / "run_report.json")
        link = self.probe_link()
        self.assertEqual(R.unsafe_output_entries(self.output), ["run_report.json"])
        self.assertEqual(R.scratch_output_entries(self.output), [link])

    def test_output_root_link_voids(self):
        os.symlink(self.output, self.outer / "linked-output")
        self.assertEqual(R.unsafe_output_entries(self.outer / "linked-output"), ["."])
        self.assertEqual(R.scratch_output_entries(self.outer / "linked-output"), [])

    def test_special_file_in_scratch(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFOs are not available")
        (self.output / "work").mkdir()
        os.mkfifo(self.output / "work" / "pipe")
        self.assertEqual(R.unsafe_output_entries(self.output), [])
        self.assertEqual(R.scratch_output_entries(self.output), ["work/pipe"])

    def test_dot_directories_are_still_not_reported(self):
        (self.output / ".venv" / "bin").mkdir(parents=True)
        os.symlink(sys.executable, self.output / ".venv" / "bin" / "python")
        self.assertEqual(R.unsafe_output_entries(self.output), [])
        self.assertEqual(R.scratch_output_entries(self.output), [])

    def test_unreadable_listing_falls_back_to_required_outputs(self):
        (self.output / "run_report.json").write_text("not json", encoding="utf-8")
        self.assertEqual(R.declared_outputs(self.output), set(R.REQUIRED_OUTPUTS))
        self.listed(["../escape", "/elsewhere/x", "a/./b/", 7])
        self.assertEqual(R.declared_outputs(self.output), set(R.REQUIRED_OUTPUTS) | {"a/b"})


if __name__ == "__main__":
    unittest.main()
