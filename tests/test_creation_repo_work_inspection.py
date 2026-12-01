"""The recovery check sees every symlink a self-test leaves beneath {work} and fails the ones that lead outside it.

    python3 -m unittest tests/test_creation_repo_work_inspection.py   (standard library only; no bytecode in task trees)

input/02_interface_and_delivery.md requires every recovery fixture beneath {work} and fails activity outside it; it
does not forbid links. strace records a path through a link under its {work} name while the kernel follows the
link, so a link beneath {work} that resolves outside {work} could carry fixture activity outside {work} past the
audit; such a link fails the recovery check, a link that resolves inside {work} does not. Resolution follows
chained links; a dangling link is judged by where its target would be.

The self-test runs as uid 65534 and often keeps its fixtures in mode-0700 directories (tempfile.mkdtemp); the
verifier runs as root without CAP_DAC_OVERRIDE or CAP_DAC_READ_SEARCH, so its own walk skipped those directories
silently and raised on a directory it could list but not search. The walk now runs as uid 65534
(inspect_work_tree). A directory or link the self-test made unreadable to itself cannot be observed and fails the
check with its own error.

The audit of format activity reads the whole strace log; the result keeps only its last 250,000 characters, and
auditing that tail alone missed activity early in a long self-test.

Without root the inspector runs as the current user, which owns the test trees; the tests that build the trees
inside the real sandbox and inspect them as root need Linux x86-64 and root and are skipped elsewhere.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HARNESS_DIR = ROOT / "tasks" / "creation" / "repository-bug-repair" / "benchmark" / "evaluator" / "harness"


def load_harness():
    spec = importlib.util.spec_from_file_location("repo_work_inspection_under_test", HARNESS_DIR / "evaluate_case.py")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


H = load_harness()


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


@unittest.skipIf(is_root(), "as root the inspector drops to uid 65534, which does not own these test trees")
class InspectorAsOwner(unittest.TestCase):
    def setUp(self):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-work-inspect-")).resolve()
        self.addCleanup(self.remove)
        self.work = self.outer / "work"
        self.work.mkdir()
        self.target = self.outer / "outside.bin"  # beside {work}, not beneath it
        self.target.write_bytes(b"x")

    def remove(self):
        for path in [self.outer, *self.outer.rglob("*")]:
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        shutil.rmtree(self.outer, True)

    def private(self, *parts):
        path = Path(tempfile.mkdtemp(dir=self.work)).joinpath(*parts)  # mode 0700, like a self-test's fixtures
        path.mkdir(parents=True, exist_ok=True)
        return path

    def rel(self, path):
        return str(path.relative_to(self.work))

    def escaping(self, found):
        return [item["path"] for item in found["outside"]]

    def test_link_resolving_inside_work_passes(self):
        store = self.private("store", "nonfinal")
        (store.parent / "outside.bin").write_bytes(b"x")  # outside the store, inside {work}
        os.symlink(store.parent / "outside.bin", store / "escape.bin")
        os.symlink("../outside.bin", store / "relative.bin")
        os.symlink(self.work, store / "work-itself")
        found = H.inspect_work_tree(self.work)
        self.assertEqual(found["symlinks"], sorted(self.rel(store / name) for name in
                                                   ("escape.bin", "relative.bin", "work-itself")))
        self.assertEqual((found["outside"], found["unreadable"], found["timed_out"]), ([], [], False))

    def test_absolute_link_outside_work_fails(self):
        store = self.private("store")
        os.symlink(self.target, store / "escape.bin")
        found = H.inspect_work_tree(self.work)
        self.assertEqual(found["outside"], [{"path": self.rel(store / "escape.bin"), "target": str(self.target),
                                             "resolves_to": str(self.target), "dangling": False}])

    def test_relative_escape_fails(self):
        store = self.private("store")
        depth = len(store.relative_to(self.work).parts)
        os.symlink("../" * (depth + 1) + "outside.bin", store / "escape.bin")
        self.assertEqual(self.escaping(H.inspect_work_tree(self.work)), [self.rel(store / "escape.bin")])

    def test_chained_link_escaping_fails(self):
        store = self.private("store")
        os.symlink(self.target, self.work / "hop")  # also escapes on its own
        os.symlink(self.work / "hop", store / "first.bin")
        found = H.inspect_work_tree(self.work)
        self.assertEqual(self.escaping(found), ["hop", self.rel(store / "first.bin")])
        self.assertEqual(found["outside"][1]["resolves_to"], str(self.target))

    def test_chain_that_returns_inside_passes(self):
        store = self.private("store")
        (store / "data.bin").write_bytes(b"x")
        os.symlink(store / "data.bin", self.outer / "bounce")  # outside {work}, pointing back in
        os.symlink(self.outer / "bounce", store / "link.bin")
        self.assertEqual(H.inspect_work_tree(self.work)["outside"], [])

    def test_dangling_link_inside_passes(self):
        store = self.private("store")
        os.symlink(store / "missing" / "segment.bin", store / "dangling.bin")
        found = H.inspect_work_tree(self.work)
        self.assertEqual((found["symlinks"], found["outside"]), ([self.rel(store / "dangling.bin")], []))

    def test_dangling_link_outside_fails(self):
        store = self.private("store")
        os.symlink(self.outer / "missing" / "segment.bin", store / "dangling.bin")
        found = H.inspect_work_tree(self.work)
        self.assertEqual(found["outside"], [{"path": self.rel(store / "dangling.bin"),
                                             "target": str(self.outer / "missing" / "segment.bin"),
                                             "resolves_to": str(self.outer / "missing" / "segment.bin"),
                                             "dangling": True}])

    def test_dangling_relative_escape_through_missing_directory_fails(self):
        store = self.private("store")
        depth = len(store.relative_to(self.work).parts)
        os.symlink("missing/" + "../" * (depth + 2) + "elsewhere", store / "dangling.bin")
        self.assertEqual(self.escaping(H.inspect_work_tree(self.work)), [self.rel(store / "dangling.bin")])

    def test_link_loop_leads_nowhere(self):
        store = self.private("store")
        os.symlink(store / "b", store / "a")
        os.symlink(store / "a", store / "b")
        found = H.inspect_work_tree(self.work)
        self.assertEqual((len(found["symlinks"]), found["outside"], found["unreadable"]), (2, [], []))

    def test_symlinked_directory_is_not_walked(self):
        elsewhere = self.outer / "elsewhere"
        elsewhere.mkdir()
        os.symlink(self.target, elsewhere / "hidden-link")
        os.symlink(elsewhere, self.work / "linked-dir")
        found = H.inspect_work_tree(self.work)
        self.assertEqual((found["symlinks"], self.escaping(found)), (["linked-dir"], ["linked-dir"]))

    def test_clean_private_tree(self):
        store = self.private("store")
        (store / "manifest.json").write_text("{}", encoding="utf-8")
        found = H.inspect_work_tree(self.work)
        self.assertEqual((found["symlinks"], found["outside"], found["unreadable"], found["timed_out"]),
                         ([], [], [], False))

    def test_directory_the_owner_cannot_read(self):
        locked = self.private("locked")
        os.symlink(self.target, locked / "escape.bin")
        locked.chmod(0)
        found = H.inspect_work_tree(self.work)
        self.assertEqual([item["path"] for item in found["unreadable"]], [self.rel(locked)])
        self.assertEqual((found["symlinks"], found["outside"]), ([], []))

    def test_listable_but_not_searchable_directory(self):
        listed = self.private("listed")
        os.symlink(self.target, listed / "escape.bin")
        (listed / "inner").mkdir()
        listed.chmod(0o600)  # names and types are listable; nothing inside can be entered or resolved
        found = H.inspect_work_tree(self.work)
        self.assertEqual(found["symlinks"], [self.rel(listed / "escape.bin")])
        self.assertEqual(sorted(item["path"] for item in found["unreadable"]),
                         [self.rel(listed / "escape.bin"), self.rel(listed / "inner")])
        self.assertEqual(found["outside"], [])


class RecoveryVerdict(unittest.TestCase):
    """recovery_probe turns the inspection into errors; everything else in the probe is held fixed."""

    def setUp(self):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-work-verdict-")).resolve()
        self.addCleanup(shutil.rmtree, self.outer, True)
        self.repo, self.work = self.outer / "repository", self.outer / "work"
        (self.repo / "src" / "pkg").mkdir(parents=True)
        self.work.mkdir()
        (self.repo / "src" / "pkg" / "recovery.py").write_text("print('{}')\n", encoding="utf-8")
        self.report = {"format": "segmentstore-v1-manifest-segments", "artifact": "src/pkg/recovery.py",
                       "command": ["{python}", "{artifact}", "--self-test", "{work}"]}
        probe = {"schema_version": "1.0", "status": "ok", "format": self.report["format"],
                 "checks": {name: True for name in H.PROBE_CHECKS}}
        self.observed = {"exit_code": 0, "output": json.dumps(probe) + "\n", "syscall_audit": ""}

    def verdict(self, inspection):
        with mock.patch.object(H, "isolated_run", return_value=dict(self.observed)), \
                mock.patch.object(H, "_audit_recovery", return_value=(True, {"errors": []})), \
                mock.patch.object(H, "inspect_work_tree", return_value=inspection):
            return H.recovery_probe(self.report, self.repo, self.work, {}, ["src/pkg/"], ["src/pkg/recovery.py"],
                                    self.outer / "audit")

    def test_clean_tree_passes(self):
        result = self.verdict({"symlinks": [], "outside": [], "unreadable": [], "timed_out": False})
        self.assertEqual((result["valid"], result["errors"], result["work_symlinks"]), (True, [], []))
        self.assertNotIn("work_unobservable", result)
        self.assertNotIn("work_symlinks_outside", result)

    def test_link_resolving_inside_passes(self):
        result = self.verdict({"symlinks": ["tmp1/store/escape.bin"], "outside": [], "unreadable": [],
                               "timed_out": False})
        self.assertEqual((result["valid"], result["errors"], result["work_symlinks"]),
                         (True, [], ["tmp1/store/escape.bin"]))

    def test_link_resolving_outside_fails(self):
        escaping = [{"path": "tmp1/store/escape.bin", "target": "/etc/hostname", "resolves_to": "/etc/hostname",
                     "dangling": False}]
        result = self.verdict({"symlinks": ["tmp1/store/escape.bin"], "outside": escaping, "unreadable": [],
                               "timed_out": False})
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"], ["recovery self-test created symlinks beneath {work} that resolve outside it"])
        self.assertEqual(result["work_symlinks_outside"], escaping)

    def test_unreadable_entry_fails_closed(self):
        unreadable = [{"path": "tmp1/locked", "error": "Permission denied"}]
        result = self.verdict({"symlinks": [], "outside": [], "unreadable": unreadable, "timed_out": False})
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"],
                         ["recovery self-test left directories or links beneath {work} that it cannot read itself"])
        self.assertEqual(result["work_unobservable"], {"unreadable": unreadable, "timed_out": False})

    def test_inspection_timeout_fails_closed(self):
        result = self.verdict({"symlinks": [], "outside": [], "unreadable": [], "timed_out": True})
        self.assertEqual(result["errors"],
                         ["recovery self-test left a tree beneath {work} that could not be inspected in time"])

    def test_inspector_failure_is_an_infrastructure_error(self):
        result = self.verdict({"infrastructure_error": "trusted work-tree inspection failed: exit 1: boom"})
        self.assertEqual(result["infrastructure_error"], "trusted work-tree inspection failed: exit 1: boom")
        self.assertEqual(result["errors"], [])


class TraceAudit(unittest.TestCase):
    """The format audit reads the whole strace log, not the 250,000-character tail kept in the result."""

    def setUp(self):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-trace-audit-")).resolve()
        self.addCleanup(shutil.rmtree, self.outer, True)
        self.repo, self.work, self.audit = self.outer / "repository", self.outer / "work", self.outer / "audit"
        (self.repo / "src" / "pkg").mkdir(parents=True)
        self.work.mkdir()
        self.audit.mkdir()
        (self.repo / "src" / "pkg" / "recovery.py").write_text("print('{}')\n", encoding="utf-8")
        self.report = {"format": "sessionarchive-jsonl-v1-v2", "artifact": "src/pkg/recovery.py",
                       "command": ["{python}", "{artifact}", "--self-test", "{work}"]}
        probe = {"schema_version": "1.0", "status": "ok", "format": self.report["format"],
                 "checks": {name: True for name in H.PROBE_CHECKS}}
        w = str(self.work)
        early = [f'24 openat(AT_FDCWD, "{w}/archive.jsonl", O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC, 0666) = 3',
                 f'24 openat(AT_FDCWD, "{w}/archive.jsonl.bak", O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC, 0666) = 4',
                 f'24 rename("{w}/archive.jsonl.tmp", "{w}/archive.jsonl") = 0']
        late = [f'24 openat(AT_FDCWD, "{w}/archive.jsonl", O_RDONLY|O_CLOEXEC) = 3'] * 6000  # compatibility reads
        text = "\n".join(early + late) + "\n"
        self.assertGreater(len(text), 250000)
        (self.audit / "syscalls.log").write_text(text, encoding="utf-8")
        self.observed = {"exit_code": 0, "output": json.dumps(probe) + "\n", "syscall_audit": text[-250000:]}
        self.clean = {"symlinks": [], "outside": [], "unreadable": [], "timed_out": False}

    def probe(self):
        with mock.patch.object(H, "isolated_run", return_value=dict(self.observed)), \
                mock.patch.object(H, "inspect_work_tree", return_value=self.clean):
            return H.recovery_probe(self.report, self.repo, self.work, {}, ["src/pkg/"], ["src/pkg/recovery.py"],
                                    self.audit)

    def test_tail_alone_misses_the_early_activity(self):
        valid, summary = H._audit_recovery(self.report["format"], H.syscall_events(self.observed["syscall_audit"], self.work))
        self.assertFalse(valid)
        self.assertIn("JSONL recovery self-test did not exercise atomic replacement", summary["errors"])

    def test_full_log_is_audited(self):
        result = self.probe()
        self.assertEqual((result["valid"], result["errors"]), (True, []))
        self.assertEqual(result["audit"]["rename_event_count"], 1)
        self.assertEqual(result["audit"]["event_count"], 6003)

    def test_streamed_and_listed_events_give_the_same_audit(self):
        text = (self.audit / "syscalls.log").read_text(encoding="utf-8")
        listed = H._audit_recovery(self.report["format"], H.syscall_events(text, self.work))
        with (self.audit / "syscalls.log").open(encoding="utf-8") as lines:
            streamed = H._audit_recovery(self.report["format"], H.iter_syscall_events(lines, self.work))
        self.assertEqual(listed, streamed)

    def test_trace_at_the_file_size_limit_is_reported(self):
        with mock.patch.object(H, "TRACE_LIMIT_BYTES", 1000):
            result = self.probe()
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"],
                         ["recovery self-test syscall trace reached its 128 MiB limit; the recovery audit is incomplete"])


def real_sandbox_available() -> bool:
    return sys.platform == "linux" and platform.machine() == "x86_64" and is_root()


SELF_TEST = r'''
import os, sys, tempfile
from pathlib import Path
mode, work, outside = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
root = Path(tempfile.mkdtemp(prefix="segmentstore-", dir=work))   # mode 0700, owned by this uid
store = root / "nested"
store.mkdir()
(store / "segment-000000.bin").write_bytes(b"\\0")
(root / "outside.bin").write_bytes(b"\\0")
if mode == "inside":
    os.symlink(str(root / "outside.bin"), store / "escape.bin")      # outside the store, inside {work}
if mode in ("outside", "locked"):
    os.symlink(outside, store / "escape.bin")
if mode == "locked":
    store.chmod(0)
print("{}")
'''


@unittest.skipUnless(real_sandbox_available(), "building fixtures as the sandbox uid needs Linux x86-64 and root")
class SandboxedFixtures(unittest.TestCase):
    """The fixtures are created by repository_worker.py inside the real sandbox, then inspected by the verifier."""

    def run_self_test(self, mode):
        outer = Path(tempfile.mkdtemp(prefix="repo-work-sandbox-")).resolve()
        self.addCleanup(shutil.rmtree, outer, True)
        repo, work, home, tmp, audit = (outer / name for name in ("repository", "work", "home", "tmp", "audit"))
        for path in (repo, work, home, tmp, audit):
            path.mkdir()
        outer.chmod(0o755)
        for path in (work, home, tmp):
            path.chmod(0o777)
        (repo / "self_test.py").write_text(SELF_TEST, encoding="utf-8")
        config = {"script": str(repo / "self_test.py"),
                  "argv": [str(repo / "self_test.py"), mode, str(work), str(outer / "outside.bin")],
                  "repository": str(repo), "write_paths": [str(work), str(home), str(tmp)]}
        (audit / "worker.json").write_text(json.dumps(config), encoding="utf-8")
        completed = subprocess.run([sys.executable, "-I", str(HARNESS_DIR / "repository_worker.py"),
                                    str(audit / "worker.json")], cwd=repo, capture_output=True, text=True, timeout=90,
                                   env={"PATH": os.environ.get("PATH", ""), "HOME": str(home), "TMPDIR": str(tmp)})
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(json.loads(completed.stdout.splitlines()[0])["sandbox_ready"]["uid"], 65534)
        (store,) = [path for path in os.listdir(work) if path.startswith("segmentstore-")]
        return work, store

    def test_link_resolving_inside_work_passes(self):
        work, store = self.run_self_test("inside")
        found = H.inspect_work_tree(work)
        self.assertEqual(found["uid"], 65534)
        self.assertEqual(found["symlinks"], [f"{store}/nested/escape.bin"])
        self.assertEqual((found["outside"], found["unreadable"]), ([], []))

    def test_link_resolving_outside_work_is_detected(self):
        work, store = self.run_self_test("outside")
        found = H.inspect_work_tree(work)
        self.assertEqual(found["uid"], 65534)
        self.assertEqual([item["path"] for item in found["outside"]], [f"{store}/nested/escape.bin"])
        self.assertEqual(found["unreadable"], [])

    def test_clean_private_tree_passes(self):
        work, _ = self.run_self_test("clean")
        found = H.inspect_work_tree(work)
        self.assertEqual((found["uid"], found["symlinks"], found["outside"], found["unreadable"]), (65534, [], [], []))

    def test_directory_unreadable_to_its_owner_is_reported(self):
        work, store = self.run_self_test("locked")
        found = H.inspect_work_tree(work)
        self.assertEqual([item["path"] for item in found["unreadable"]], [f"{store}/nested"])
        self.assertEqual((found["symlinks"], found["outside"]), ([], []))


if __name__ == "__main__":
    unittest.main()
