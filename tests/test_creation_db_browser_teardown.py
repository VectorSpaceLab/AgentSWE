"""Database analytics: the trusted dashboard probe stops all of Chromium, always reports, and a caller timeout leaves
nothing running.

database-analytics replays the candidate dashboard with the same Chromium worker (benchmark/evaluator/browser_probe.mjs,
run by trusted_evidence.dashboard -> trusted_evidence.browser) as schema-guided-web-extraction. It got the same teardown:
Chromium in its own process group, SIGTERM to the group, a bounded wait for the browser, SIGKILL for what is left,
profile removal with retries that never aborts the result, the group killed when the worker exits or is stopped, and a
browser_group.json record that lets trusted_evidence.browser kill the group and remove the profile when its timeout
(still an infrastructure error) kills only the Node worker.

    python3 -m unittest tests/test_creation_db_browser_teardown.py   (needs Node.js 22+ on PATH for the probe tests)

The stand-in browser and the test cases are those of tests/test_creation_schema_browser_teardown.py, run against the
database-analytics evaluator. trusted_evidence.py is one shared file: every Creation copy must stay byte-identical.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB_EVALUATOR = ROOT / "tasks" / "creation" / "database-analytics" / "benchmark" / "evaluator"


def load_cases():
    path = Path(__file__).with_name("test_creation_schema_browser_teardown.py")
    spec = importlib.util.spec_from_file_location("schema_browser_teardown_cases", path)
    module = importlib.util.module_from_spec(spec)
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    return module


CASES = load_cases()


class DatabaseProbeTeardown(CASES.ProbeTeardown):
    EVALUATOR = DB_EVALUATOR


class DatabaseCallerTimeout(CASES.CallerTimeout):
    EVALUATOR = DB_EVALUATOR


class SharedTrustedEvidence(unittest.TestCase):
    def test_every_copy_is_byte_identical(self):
        copies = sorted((ROOT / "tasks" / "creation").glob("*/benchmark/evaluator/trusted_evidence.py")) + \
                 sorted((ROOT / "tasks" / "creation").glob("*/adapter/eval-template/solution/trusted_evidence.py"))
        names = {path.relative_to(ROOT / "tasks" / "creation").parts[0] for path in copies}
        self.assertTrue({"database-analytics", "schema-guided-web-extraction", "web-research-report"} <= names, names)
        self.assertGreaterEqual(len(copies), 6)
        reference = copies[0].read_bytes()
        for path in copies[1:]:
            with self.subTest(copy=str(path.relative_to(ROOT))):
                self.assertEqual(path.read_bytes(), reference)


if __name__ == "__main__":
    unittest.main()
