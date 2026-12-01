"""Submitted repository code may start bounded Python subprocesses; nothing else gains process rights.

    python3 -m unittest tests/test_creation_repo_controlled_process.py   (standard library only; no bytecode in task trees)

input/03_requirements_and_constraints.md allows controlled argv-based subprocesses with bounded output and timeouts.
The harness runs submitted code (public tests, hidden checks, the recovery self-test) in repository_worker.py's
sandbox, which denies fork/vfork/execve/execveat, so `subprocess.run([sys.executable, probe, ...], timeout=...)` failed
with PermissionError: a recovery self-test that simulates interruption in a child process could not run at all.
The worker now forks a trusted broker before entering the sandbox (controlled_process_broker.py). The broker accepts
only the existing Python runtime running a regular .py file of the read-only patched repository, with string argv, a
finite timeout of at most 90 s, a cwd inside the sandbox roots and no loader/interpreter environment changes; each
child enters the same sandbox before the file runs. Shells, other binaries, `-c`/`-m`, stdin and Popen stay denied.

The policy and the broker round trip run everywhere with a stand-in sandbox. The real sandbox (Landlock, seccomp,
uid 65534) needs Linux x86-64 and root; that test is skipped elsewhere.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks" / "creation" / "repository-bug-repair"
HARNESS_DIR = TASK / "benchmark" / "evaluator" / "harness"
BROKER = HARNESS_DIR / "controlled_process_broker.py"
WORKER = HARNESS_DIR / "repository_worker.py"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


class Roots:
    """A patched repository, a writable work directory, HOME and TMPDIR, as isolated_run lays them out."""

    def __init__(self, test: unittest.TestCase):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-controlled-")).resolve()
        test.addCleanup(shutil.rmtree, self.outer, True)
        self.repo = self.outer / "repository"
        self.work = self.outer / "recovery-work"
        self.home = self.outer / "home"
        self.tmp = self.outer / "process-tmp"
        for path in (self.repo / "src" / "pkg", self.repo / "tools", self.work, self.home, self.tmp):
            path.mkdir(parents=True)
        (self.repo / "tools" / "probe.py").write_text("print('probe')\n", encoding="utf-8")
        (self.repo / "tools" / "data.txt").write_text("not python\n", encoding="utf-8")
        (self.work / "scratch.py").write_text("print('scratch')\n", encoding="utf-8")
        self.outer.chmod(0o755)  # as isolated_run lays them out for the sandbox uid
        for path in (self.work, self.home, self.tmp):
            path.chmod(0o777)
        self.audit = self.outer / "audit.jsonl"
        self.config = {"repository": str(self.repo), "write_paths": [str(self.work), str(self.home), str(self.tmp)],
                       "controlled_process_audit": str(self.audit)}
        self.baseline = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "TMPDIR": str(self.tmp),
                         "PYTHONPATH": str(self.repo / "src"), "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8"}

    def request(self, *args, **fields):
        value = {"args": [sys.executable, str(self.repo / "tools" / "probe.py"), *args], "timeout": 10,
                 "cwd": str(self.work), "env": None}
        value.update(fields)
        return value


class RequestPolicy(unittest.TestCase):
    def setUp(self):
        self.broker = load(BROKER, "repo_broker_policy_under_test")
        self.roots = Roots(self)

    def validate(self, request, remaining=90.0):
        return self.broker.validate(request, self.roots.config, self.roots.baseline, remaining)

    def test_bounded_repository_python_file_is_accepted(self):
        valid = self.validate(self.roots.request("--self-test", str(self.roots.work), timeout=30))
        self.assertEqual(valid["args"], [sys.executable, str(self.roots.repo / "tools" / "probe.py"),
                                         "--self-test", str(self.roots.work)])
        self.assertEqual(valid["cwd"], str(self.roots.work))
        self.assertEqual(valid["env"], self.roots.baseline)
        self.assertEqual(valid["timeout"], 30.0)

    def test_relative_script_and_timeout_capped_by_the_remaining_envelope(self):
        valid = self.validate(self.roots.request(cwd=str(self.roots.repo),
                                                 args=[sys.executable, "tools/probe.py"]), remaining=4.0)
        self.assertEqual(valid["args"][1], str(self.roots.repo / "tools" / "probe.py"))
        self.assertEqual(valid["timeout"], 4.0)

    def test_safe_environment_changes_are_accepted(self):
        env = dict(self.roots.baseline, HOME=str(self.roots.work / "home"), PROBE_MODE="crash", TMPDIR=str(self.roots.tmp))
        (self.roots.work / "home").mkdir()
        self.assertEqual(self.validate(self.roots.request(env=env))["env"], env)

    def test_denied_requests(self):
        roots = self.roots
        sh = shutil.which("sh") or "/bin/sh"
        denied = {
            "shell binary": roots.request(args=[sh, "-c", "echo hi"]),
            "other binary": roots.request(args=[shutil.which("env") or "/usr/bin/env", "python3"]),
            "python -c": roots.request(args=[sys.executable, "-c", "print(1)"]),
            "python -m": roots.request(args=[sys.executable, "-m", "unittest"]),
            "interpreter only": roots.request(args=[sys.executable]),
            "file in the writable work directory": roots.request(args=[sys.executable, str(roots.work / "scratch.py")]),
            "non-Python repository file": roots.request(args=[sys.executable, str(roots.repo / "tools" / "data.txt")]),
            "missing file": roots.request(args=[sys.executable, str(roots.repo / "tools" / "missing.py")]),
            "traversal out of the repository": roots.request(args=[sys.executable, str(roots.repo / ".." / "x.py")]),
            "argument with a newline": roots.request("a\nb"),
            "non-string argument": roots.request(args=[sys.executable, str(roots.repo / "tools" / "probe.py"), 3]),
            "string command": roots.request(args=f"{sys.executable} tools/probe.py"),
            "no timeout": roots.request(timeout=None),
            "timeout above 90 s": roots.request(timeout=91),
            "zero timeout": roots.request(timeout=0),
            "boolean timeout": roots.request(timeout=True),
            "infinite timeout": roots.request(timeout=float("inf")),
            "unknown request field": dict(roots.request(), stdin="x"),
            "cwd outside the sandbox roots": roots.request(cwd=str(roots.outer)),
            "LD_PRELOAD": roots.request(env=dict(roots.baseline, LD_PRELOAD="/tmp/x.so")),
            "PATH change": roots.request(env=dict(roots.baseline, PATH="/tmp")),
            "PYTHONPATH change": roots.request(env=dict(roots.baseline, PYTHONPATH="/tmp")),
            "PYTHONSTARTUP": roots.request(env=dict(roots.baseline, PYTHONSTARTUP="/tmp/x.py")),
            "HOME outside the writable roots": roots.request(env=dict(roots.baseline, HOME=str(roots.outer))),
            "non-string environment value": roots.request(env=dict(roots.baseline, X=1)),
        }
        for label, request in denied.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    self.validate(request)
        with self.subTest("envelope exhausted"), self.assertRaises(ValueError):
            self.validate(roots.request(), remaining=0)


@contextlib.contextmanager
def real_standard_streams():
    """print() in a forked child must reach file descriptors 1 and 2 even when the test runner buffers output."""
    out, err = open(1, "w", closefd=False), open(2, "w", closefd=False)
    with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
        yield
    out.close(), err.close()


def stand_in_sandbox(read_paths, write_paths):
    """Attest what the broker requires; the real Landlock/seccomp sandbox is exercised by RealSandbox below."""
    return {"landlock_abi": 0, "seccomp": True, "uid": 65534, "network": "denied", "processes": "denied",
            "writes": [str(path) for path in write_paths]}


class BrokerRoundTrip(unittest.TestCase):
    """install() forks the broker; subprocess.run in this process then goes through it to a fresh child."""

    def setUp(self):
        self.broker = load(BROKER, "repo_broker_round_trip_under_test")
        self.roots = Roots(self)
        tools = self.roots.repo / "tools"
        (tools / "echo_args.py").write_text(
            "import os, sys\nprint('args', sys.argv[1:], os.getcwd())\nprint('to stderr', file=sys.stderr)\n",
            encoding="utf-8")
        (tools / "exit7.py").write_text("import os\nprint('before exit', flush=True)\nos._exit(7)\n",
                                        encoding="utf-8")
        (tools / "sleep.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        (tools / "flood.py").write_text("import sys\nsys.stdout.write('x' * 400000)\n", encoding="utf-8")
        (tools / "fail.py").write_text("raise SystemExit('bad state')\n", encoding="utf-8")
        fake_resource = types.SimpleNamespace(setrlimit=lambda *args: None, RLIMIT_AS=0, RLIMIT_CPU=0,
                                              RLIMIT_FSIZE=0, RLIMIT_CORE=0)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(real_standard_streams())
        stack.enter_context(mock.patch.object(self.broker, "deny_session_escape", lambda: None))
        stack.enter_context(mock.patch.object(self.broker, "resource", fake_resource))
        stack.enter_context(mock.patch.dict(os.environ, self.roots.baseline, clear=False))
        previous = os.getcwd()
        os.chdir(self.roots.repo)  # the worker runs submitted code with the repository as its cwd
        stack.callback(os.chdir, previous)
        self.real_run = subprocess.run
        self.close = self.broker.install(self.roots.config, stand_in_sandbox)
        self.addCleanup(self.restore)

    def restore(self):
        if subprocess.run is not self.real_run:
            self.close()

    def script(self, name):
        return str(self.roots.repo / "tools" / name)

    def test_captured_output_return_code_and_cwd(self):
        completed = subprocess.run([sys.executable, self.script("echo_args.py"), "--self-test", "w"],
                                   capture_output=True, text=True, timeout=20, cwd=self.roots.work)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, f"args ['--self-test', 'w'] {self.roots.work}\n")
        self.assertEqual(completed.stderr, "to stderr\n")

    def test_os_exit_code_and_check(self):
        completed = subprocess.run([sys.executable, self.script("exit7.py")], capture_output=True, timeout=20)
        self.assertEqual((completed.returncode, completed.stdout), (7, b"before exit\n"))
        with self.assertRaises(subprocess.CalledProcessError):
            subprocess.run([sys.executable, self.script("fail.py")], capture_output=True, timeout=20, check=True)

    def test_timeout_kills_the_child(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run([sys.executable, self.script("sleep.py")], capture_output=True, timeout=0.5)

    def test_output_limit(self):
        with self.assertRaises(PermissionError):
            subprocess.run([sys.executable, self.script("flood.py")], capture_output=True, timeout=20)

    def test_denied_forms_raise_permission_error(self):
        forms = {
            "shell": dict(args="echo hi", shell=True, timeout=5),
            "stdin data": dict(args=[sys.executable, self.script("echo_args.py")], input=b"x", timeout=5),
            "file output": dict(args=[sys.executable, self.script("echo_args.py")], stdout=subprocess.DEVNULL, timeout=5),
            "no timeout": dict(args=[sys.executable, self.script("echo_args.py")], capture_output=True),
            "binary": dict(args=[shutil.which("true") or "/usr/bin/true"], capture_output=True, timeout=5),
        }
        for label, kwargs in forms.items():
            with self.subTest(label), self.assertRaises(PermissionError):
                subprocess.run(**kwargs)

    def test_audit_records_each_request_and_close_restores_run(self):
        subprocess.run([sys.executable, self.script("echo_args.py")], capture_output=True, timeout=20)
        with self.assertRaises(PermissionError):
            subprocess.run([sys.executable, "-c", "pass"], capture_output=True, timeout=20)
        self.close()
        self.assertIs(subprocess.run, self.real_run)
        events = [json.loads(line) for line in self.roots.audit.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([event["allowed"] for event in events], [True, False])
        self.assertEqual(events[0]["script"], self.script("echo_args.py"))
        self.assertIn("Only a repository Python file", events[1]["reason"])

    def test_child_count_limit(self):
        for _ in range(self.broker.MAX_CHILDREN):
            subprocess.run([sys.executable, self.script("exit7.py")], capture_output=True, timeout=20)
        with self.assertRaises(PermissionError):
            subprocess.run([sys.executable, self.script("exit7.py")], capture_output=True, timeout=20)


class Wiring(unittest.TestCase):
    def test_isolated_run_enables_the_broker_and_the_verifier_stages_it(self):
        harness = (HARNESS_DIR / "evaluate_case.py").read_text(encoding="utf-8")
        self.assertIn("'controlled_python_children': True", harness)
        self.assertIn("'controlled_process_audit':", harness)
        worker = WORKER.read_text(encoding="utf-8")
        self.assertIn("with_name('controlled_process_broker.py')", worker)
        adapter = (TASK / "adapter" / "adapter.py").read_text(encoding="utf-8")
        self.assertIn("'evaluator/harness/controlled_process_broker.py'", adapter)
        self.assertIn("'tests/controlled_process_broker.py'", adapter)


def real_sandbox_available() -> bool:
    return (sys.platform == "linux" and platform.machine() == "x86_64" and hasattr(os, "geteuid")
            and os.geteuid() == 0)


@unittest.skipUnless(real_sandbox_available(), "the real repository sandbox needs Linux x86-64 and root")
class RealSandbox(unittest.TestCase):
    """repository_worker.py with the real sandbox: the child is uid 65534, cannot fork, and cannot write the repo."""

    def test_worker_child_runs_inside_the_sandbox(self):
        roots = Roots(self)
        tools = roots.repo / "tools"
        (tools / "child.py").write_text(
            "import json, os, sys\n"
            "result = {'uid': os.getuid(), 'cwd': os.getcwd(), 'argv': sys.argv[1:]}\n"
            "try:\n    pid = os.fork()\nexcept OSError as exc:\n    result['fork'] = exc.errno\n"
            "else:\n    result['fork'] = 'allowed'\n    os._exit(0) if pid == 0 else None\n"
            "try:\n    open(os.path.join(sys.argv[1], 'x.txt'), 'w').write('x')\nexcept OSError as exc:\n"
            "    result['repo_write'] = exc.errno\nelse:\n    result['repo_write'] = 'allowed'\n"
            "open('child.txt', 'w').write('ok')\n"
            "print(json.dumps(result))\n", encoding="utf-8")
        # The parent runs as the sandbox uid and works in a mode-0700 directory it creates (tempfile.mkdtemp), one
        # level deeper than {work}; the verifier's root has no CAP_DAC_OVERRIDE to look inside it.
        (roots.repo / "main.py").write_text(
            "import json, os, pathlib, subprocess, sys, tempfile\n"
            f"case = pathlib.Path(tempfile.mkdtemp(dir={str(roots.work)!r})) / 'case'\n"
            "case.mkdir()\n"
            f"done = subprocess.run([sys.executable, {str(tools / 'child.py')!r}, {str(roots.repo)!r}], "
            "cwd=case, capture_output=True, text=True, timeout=30)\n"
            "print(json.dumps({'rc': done.returncode, 'child': json.loads(done.stdout or '{}'), 'err': done.stderr,"
            " 'case': str(case), 'written': (case / 'child.txt').read_text()}))\n"
            "try:\n    subprocess.Popen([sys.executable, '-c', 'pass'])\nexcept OSError as exc:\n"
            "    print(json.dumps({'popen': exc.errno}))\n", encoding="utf-8")
        audit = roots.outer / "audit"
        audit.mkdir()
        config = dict(roots.config, script=str(roots.repo / "main.py"), argv=[str(roots.repo / "main.py")],
                      controlled_python_children=True, controlled_process_audit=str(audit / "broker.jsonl"))
        (audit / "worker.json").write_text(json.dumps(config), encoding="utf-8")
        env = dict(roots.baseline, PATH=os.environ.get("PATH", ""))
        completed = subprocess.run([sys.executable, "-I", str(WORKER), str(audit / "worker.json")], cwd=roots.repo,
                                   env=env, capture_output=True, text=True, timeout=90)
        lines = [json.loads(line) for line in completed.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        ready = lines[0]["sandbox_ready"]
        self.assertEqual((ready["uid"], ready["processes"]), (65534, "denied"))
        self.assertEqual(ready["controlled_python_children"]["max_total"], 32)
        result = lines[1]
        self.assertEqual(result["rc"], 0, result)
        self.assertEqual(result["child"]["uid"], 65534)
        self.assertEqual(result["child"]["cwd"], result["case"])
        self.assertEqual(result["child"]["fork"], 1)  # EPERM
        self.assertNotEqual(result["child"]["repo_write"], "allowed")
        self.assertEqual(result["written"], "ok")
        self.assertEqual(lines[2], {"popen": 1})
        events = [json.loads(line) for line in (audit / "broker.jsonl").read_text().splitlines()]
        self.assertEqual([event["allowed"] for event in events], [True])


if __name__ == "__main__":
    unittest.main()
