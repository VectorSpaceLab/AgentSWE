"""Creation document QA: the browser check has a wall clock that fits large reviews, and a check that runs out of
time ends with everything it started (stdlib unittest; POSIX process groups).

adapter/evaluator/harness/evaluate_case.py ran every trusted check, the browser check included, with a 90 s wall
clock. The browser check selects every claim and evidence target and captures each target three times, so large but
valid reviews took longer than 90 s; the case then ended as an infrastructure error with no score. The browser check
now has 600 s (the static checks keep 90 s), the candidate task's Harbor verifier timeout (adapter.py) is 900 s so it
covers all three checks, and a check that times out is killed together with its process group (the browser) and
reported as an infrastructure error instead of hanging."""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADAPTER = ROOT / "tasks" / "creation" / "evidence-grounded-document-qa" / "adapter"
HARNESS = ADAPTER / "evaluator" / "harness" / "evaluate_case.py"


def load_harness():
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no bytecode in the task tree
    try:
        spec = importlib.util.spec_from_file_location("qa_evaluate_case_test", HARNESS)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = saved


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class BrowserTimeout(unittest.TestCase):
    def setUp(self):
        self.harness = load_harness()

    def test_limits_fit_inside_the_verifier_timeout(self):
        self.assertEqual(self.harness.STATIC_CHECK_SECONDS, 90)
        self.assertGreaterEqual(self.harness.BROWSER_CHECK_SECONDS, 600)
        toml = ADAPTER.joinpath("adapter.py").read_text(encoding="utf-8")
        body = toml[toml.index("def task_toml("):toml.index("def candidate_task_toml(")]
        verifier = float(re.search(r"\[verifier\]\ntimeout_sec = ([0-9.]+)", body).group(1))
        checks = 2 * self.harness.STATIC_CHECK_SECONDS + self.harness.BROWSER_CHECK_SECONDS
        self.assertGreaterEqual(verifier - checks, 60, "the verifier needs room for source extraction and scoring")

    def test_browser_check_uses_the_browser_limit(self):
        tree = ast.parse(HARNESS.read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "execute"]
        browser = [c for c in calls if any(isinstance(k.value, ast.Name) and k.value.id == "BROWSER_CHECK_SECONDS"
                                           for k in c.keywords if k.arg == "timeout")]
        self.assertEqual(len(browser), 1)
        self.assertIn("NODE", ast.unparse(browser[0]))

    @unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups")
    def test_a_timed_out_check_ends_with_its_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            # Stands in for node starting a browser and never answering.
            script = (f"import subprocess,time,pathlib;child=subprocess.Popen(['sleep','120']);"
                      f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid));time.sleep(120)")
            started = time.monotonic()
            value = self.harness.execute([sys.executable, "-c", script], timeout=2)
            self.assertLess(time.monotonic() - started, 60)
            self.assertTrue(value["infrastructure_error"])
            self.assertFalse(value["valid"])
            self.assertIn("TimeoutExpired", value["errors"][0])
            child = int(pid_file.read_text())
            deadline = time.monotonic() + 10
            while alive(child) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(alive(child), "the check's child process survived the timeout")

    def test_a_finished_check_is_read_as_before(self):
        value = self.harness.execute([sys.executable, "-c", "import json;print(json.dumps({'valid': True}))"])
        self.assertEqual(value, {"valid": True, "exit_code": 0})


if __name__ == "__main__":
    unittest.main()
