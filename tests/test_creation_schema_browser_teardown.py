"""Schema-guided web extraction: the trusted browser probe stops all of Chromium and always reports its result.

browser_probe.mjs (the verifier's independent browser replay) sent SIGTERM to the Chromium main process and removed
the profile directory at once. Chromium and its helper processes keep writing into that profile while they shut down,
so the recursive removal could fail with ENOTEMPTY; the error escaped the `finally` block, Node exited before printing
the observation JSON, and the case's Candidate verification became an infrastructure error instead of a result.
Helpers that outlive the main process also kept writing after it had exited.

The probe now starts Chromium in its own process group, sends SIGTERM to the whole group, waits at most two seconds
for the browser to exit, kills what is left of the group, and removes the profile with retries that re-read it; a
profile that still cannot be removed never replaces the result. If the probe itself exits or is stopped by a signal,
the group is killed with it. While Chromium runs, the probe records its process group and profile next to the plan
(browser_group.json); trusted_evidence.browser, which runs the probe with a timeout that kills only the Node worker,
then kills that group and removes the profile, so a timeout (still an infrastructure error) leaves nothing running.

    python3 -m unittest tests/test_creation_schema_browser_teardown.py   (needs Node.js 22+ on PATH; skipped otherwise)

A stand-in "Chromium" (a Node script) answers `--version`, announces a DevTools endpoint nobody listens on, keeps
creating files in its profile, and starts a helper process that ignores SIGTERM and keeps writing into the profile
after the stand-in itself has exited. With the previous teardowns the probe crashed with ENOTEMPTY, or left the
profile and a live helper behind.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
EVALUATOR = ROOT / "tasks" / "creation" / "schema-guided-web-extraction" / "benchmark" / "evaluator"
NODE = shutil.which("node")

FAKE_CHROMIUM = r"""#!/usr/bin/env node
const fs = require('node:fs'); const path = require('node:path');
const {Worker} = require('node:worker_threads'); const {spawn} = require('node:child_process');
if (process.argv.includes('--version')) { console.log('Stand-in Chromium 1.0'); process.exit(0); }
const profile = process.argv.find(a => a.startsWith('--user-data-dir=')).slice('--user-data-dir='.length);
const busy = path.join(profile, 'Default'); fs.mkdirSync(busy, {recursive: true});
const churn = (dir, tag) => `const fs = require('node:fs'); const dir = ${JSON.stringify(dir)};
  for (;;) { for (let i = 0; i < 8; i++) try { fs.writeFileSync(dir + '/${tag}-' + i, 'x'); } catch {}
             for (let i = 0; i < 8; i++) try { fs.unlinkSync(dir + '/${tag}-' + i); } catch {} }`;
// Like a running browser, keep changing files in the profile until the process ends ...
new Worker(churn(busy, 'main'), {eval: true});
// ... and like a browser helper, keep doing so after the browser itself has exited (SIGTERM is ignored).
const helper = spawn(process.execPath, ['-e', `process.on('SIGTERM', () => {});
  require('node:fs').writeFileSync(${JSON.stringify(process.env.HELPER_PID_FILE)}, String(process.pid));
  ${churn(busy, 'helper')}`], {stdio: 'ignore'});
fs.writeFileSync(process.env.HELPER_PID_FILE + '.main', String(process.pid));
const ready = setInterval(() => {
  if (fs.existsSync(process.env.HELPER_PID_FILE)) {
    clearInterval(ready);
    setTimeout(() => process.stderr.write('DevTools listening on ws://127.0.0.1:9/devtools/browser/stand-in\n'),
               Number(process.env.ANNOUNCE_DELAY_MS || 0));
  }
}, 10);
process.on('SIGTERM', () => setTimeout(() => process.exit(0), Number(process.env.FLUSH_MS)));
setInterval(() => {}, 1000);
"""


@unittest.skipUnless(NODE, "Node.js is not on PATH")
class StandInBrowser(unittest.TestCase):
    EVALUATOR = EVALUATOR  # the evaluator directory whose browser_probe.mjs / trusted_evidence.py are tested

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="schema-probe-teardown-")
        self.root = Path(self.tmp.name)
        version = subprocess.run([NODE, "-e", "process.stdout.write(String(typeof WebSocket))"],
                                 capture_output=True, text=True, check=False).stdout
        if version != "function":
            self.skipTest("Node.js without a global WebSocket (needs 22+)")
        self.chromium = self.root / "chromium"
        self.chromium.write_text(FAKE_CHROMIUM, encoding="utf-8")
        self.chromium.chmod(0o755)
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps({"files": {}, "entry": "index.html", "steps": []}), encoding="utf-8")
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.helper_pid_file = self.root / "helper.pid"

    def tearDown(self):
        for pid in (self.helper_pid(), self.helper_pid(".main")):
            if pid is not None and self.alive(pid):  # never leave a stand-in process running, even when a test fails
                os.kill(pid, signal.SIGKILL)
        self.tmp.cleanup()

    def helper_pid(self, suffix: str = ""):
        try:
            return int(Path(str(self.helper_pid_file) + suffix).read_text())
        except (OSError, ValueError):
            return None

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def assert_helper_gone(self):
        for suffix in ("", ".main"):
            pid = self.helper_pid(suffix)
            self.assertIsNotNone(pid, "the stand-in browser did not start")
            deadline = time.monotonic() + 3
            while self.alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(self.alive(pid), "a browser process outlived the probe")

    def env(self, **extra) -> dict:
        return dict(os.environ, CHROMIUM=str(self.chromium), TMPDIR=str(self.scratch),
                    HELPER_PID_FILE=str(self.helper_pid_file), **extra)

    def probe(self, flush_ms: int) -> subprocess.CompletedProcess:
        return subprocess.run([NODE, str(self.EVALUATOR / "browser_probe.mjs"), str(self.plan)], capture_output=True, text=True, timeout=60,
                              env=self.env(FLUSH_MS=str(flush_ms)))

    def check(self, completed: subprocess.CompletedProcess):
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("ENOTEMPTY", completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["protocol"], "trusted-browser-observation-v1")
        self.assert_helper_gone()
        self.assertEqual(list(self.scratch.glob("data-web-chrome-*")), [])


class ProbeTeardown(StandInBrowser):
    def test_stops_the_browser_group_then_removes_the_profile(self):
        self.check(self.probe(flush_ms=300))

    def test_a_browser_slower_than_the_wait_is_killed_and_the_result_still_printed(self):
        self.check(self.probe(flush_ms=3500))

    def test_the_browser_group_is_killed_when_the_probe_is_stopped(self):
        # The stand-in delays its DevTools announcement, so the probe is still waiting for the browser when stopped.
        probe = subprocess.Popen([NODE, str(self.EVALUATOR / "browser_probe.mjs"), str(self.plan)], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, env=self.env(FLUSH_MS="300", ANNOUNCE_DELAY_MS="30000"))
        try:
            deadline = time.monotonic() + 20
            while self.helper_pid() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            probe.send_signal(signal.SIGTERM)
            self.assertEqual(probe.wait(timeout=20), 128 + signal.SIGTERM)
        finally:
            if probe.poll() is None:
                probe.kill()
        self.assert_helper_gone()



def load_trusted_evidence(evaluator: Path = EVALUATOR):
    spec = importlib.util.spec_from_file_location("trusted_evidence_under_test", evaluator / "trusted_evidence.py")
    module = importlib.util.module_from_spec(spec)
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no bytecode in the task tree
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    return module


class CallerTimeout(StandInBrowser):
    """trusted_evidence.browser runs the probe with a timeout that kills the Node worker; the browser must die too."""

    def browser(self, timeout=None, **extra):
        trusted = load_trusted_evidence(self.EVALUATOR)
        run = subprocess.run
        def shortened(*args, **kwargs):
            return run(*args, **dict(kwargs, timeout=timeout or kwargs.get("timeout")))
        work = self.root / "work"
        with mock.patch.dict(os.environ, self.env(NODE=NODE, **extra), clear=True), \
                mock.patch.object(trusted.subprocess, "run", shortened):
            result = trusted.browser({}, "index.html", [], work)
        self.assertFalse((work / "browser_group.json").exists())
        self.assertEqual(json.loads((work / "browser_evidence.json").read_text()), result)
        return result

    def test_timeout_kills_the_browser_group_and_removes_the_profile(self):
        result = self.browser(timeout=2, FLUSH_MS="300", ANNOUNCE_DELAY_MS="30000")
        self.assertEqual(set(result), {"valid", "evaluation_state", "errors", "snapshots"})
        self.assertEqual((result["valid"], result["evaluation_state"], result["snapshots"]), (False, "infrastructure_error", []))
        self.assertEqual(len(result["errors"]), 1)
        self.assertRegex(result["errors"][0], r"^TimeoutExpired: Command .* timed out after 2 seconds$")
        self.assert_helper_gone()
        self.assertEqual(list(self.scratch.glob("data-web-chrome-*")), [])

    def test_normal_run_through_the_caller_leaves_nothing(self):
        result = self.browser(FLUSH_MS="300")
        self.assertEqual(result["evaluation_state"], "infrastructure_error")  # the stand-in has no DevTools endpoint
        self.assert_helper_gone()
        self.assertEqual(list(self.scratch.glob("data-web-chrome-*")), [])


if __name__ == "__main__":
    unittest.main()
