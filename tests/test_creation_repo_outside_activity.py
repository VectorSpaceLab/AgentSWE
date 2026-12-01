"""Recovery self-test activity outside {work} fails recovery validation, as the interface says.

    python3 -m unittest tests/test_creation_repo_outside_activity.py   (standard library only; no bytecode in task trees)

input/02_interface_and_delivery.md: "Create every recovery fixture beneath `{work}`. ... A print-only probe, activity
outside `{work}`, or ceremonial files unrelated to the named format fails recovery validation even if all six
booleans are `true`." The audit only looked beneath {work}, so a self-test could keep its fixtures in TMPDIR or
HOME (both writable in the sandbox) unnoticed. The harness now reads the self-test's strace log for successful
calls that create, modify or remove a file or directory outside {work}. Reads and failed calls never count. An
anonymous library scratch file (O_TMPFILE, or created exclusively and unlinked before the process names another
path, as SQLite's temporary files are) is not a fixture and does not count, nor do /dev, /proc, /sys and the
evaluator's own files.

The parser tests use synthetic strace lines. The real-sandbox test (a self-test traced inside the sandbox) needs
Linux x86-64, root and strace, and is skipped elsewhere.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HARNESS_DIR = ROOT / "tasks" / "creation" / "repository-bug-repair" / "benchmark" / "evaluator" / "harness"


def load_harness():
    spec = importlib.util.spec_from_file_location("repo_outside_activity_under_test", HARNESS_DIR / "evaluate_case.py")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


H = load_harness()
T = "/tmp/repair-v4-abc"
WORK, REPO, TMP, HOME = f"{T}/recovery-work", f"{T}/repository", f"{T}/process-tmp", f"{T}/home"


def found(*lines, trusted_files=(), trusted_dirs=()):
    return H.outside_activity(list(lines), Path(WORK), Path(REPO), trusted_files, trusted_dirs)


class Parser(unittest.TestCase):
    def test_fixture_in_tmpdir_counts(self):
        self.assertEqual(found(f'24 mkdir("{TMP}/tmpk2x9", 0700) = 0',
                               f'24 openat(AT_FDCWD, "{TMP}/tmpk2x9/archive.jsonl", O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC, 0666) = 3',
                               f'24 rename("{TMP}/tmpk2x9/a.tmp", "{TMP}/tmpk2x9/archive.jsonl") = 0'),
                         [{"syscall": "mkdir", "path": f"{TMP}/tmpk2x9"},
                          {"syscall": "openat", "path": f"{TMP}/tmpk2x9/archive.jsonl"},
                          {"syscall": "rename", "path": f"{TMP}/tmpk2x9/a.tmp"},
                          {"syscall": "rename", "path": f"{TMP}/tmpk2x9/archive.jsonl"}])

    def test_activity_beneath_work_does_not_count(self):
        self.assertEqual(found(f'24 mkdir("{WORK}/store", 0777) = 0',
                               f'24 openat(AT_FDCWD, "{WORK}/store/manifest.json", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 3',
                               f'24 rename("{WORK}/store/m.tmp", "{WORK}/store/manifest.json") = 0',
                               f'24 unlink("{WORK}/store/old.bin") = 0',
                               f'24 symlink("{T}/elsewhere", "{WORK}/store/link") = 0'), [])

    def test_reads_and_failed_calls_never_count(self):
        self.assertEqual(found(f'24 openat(AT_FDCWD, "{REPO}/tests/fixtures/sample.jsonl", O_RDONLY|O_CLOEXEC) = 3',
                               f'24 stat("{TMP}", {{st_mode=S_IFDIR|0777, st_size=4096, ...}}) = 0',
                               f'24 openat(AT_FDCWD, "{TMP}", O_RDONLY|O_CLOEXEC|O_PATH) = 6',
                               f'24 openat(AT_FDCWD, "{REPO}/src/pkg/__pycache__/x.pyc.123", O_WRONLY|O_CREAT|O_EXCL, 0644) = -1 EACCES (Permission denied)',
                               f'24 mkdir("/opt/elsewhere", 0777) = -1 EACCES (Permission denied)'), [])

    def test_split_lines_of_concurrent_processes(self):
        self.assertEqual(found(f'29 openat(AT_FDCWD, "{HOME}/state.db", O_RDWR|O_CREAT|O_CLOEXEC, 0644 <unfinished ...>',
                               f'28 lstat("/opt",  <unfinished ...>',
                               '29 <... openat resumed>)             = 4',
                               '28 <... lstat resumed>{st_mode=S_IFDIR|0755, st_size=4096, ...}) = 0',
                               f'30 openat(AT_FDCWD, "{HOME}/other.db", O_RDWR|O_CREAT, 0644 <unfinished ...>',
                               '30 <... openat resumed>)             = -1 EACCES (Permission denied)'),
                         [{"syscall": "openat", "path": f"{HOME}/state.db"}])

    def test_sqlite_scratch_file_does_not_count(self):
        # SQLite's temporary file, verbatim apart from the directory: created exclusively, unlinked at once
        self.assertEqual(found(f'24 access("{TMP}/etilqs_3aa3700a80805d16", F_OK) = -1 ENOENT (No such file or directory)',
                               f'24 openat(AT_FDCWD, "{TMP}/etilqs_3aa3700a80805d16", O_RDWR|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC, 0600) = 4',
                               '24 newfstatat(4, "", {st_mode=S_IFREG|0600, st_size=0, ...}, AT_EMPTY_PATH) = 0',
                               f'24 unlink("{TMP}/etilqs_3aa3700a80805d16") = 0',
                               f'24 newfstatat(AT_FDCWD, "{WORK}/c.db", {{st_mode=S_IFREG|0644, ...}}, 0) = 0'), [])

    def test_unnamed_temporary_file_does_not_count(self):
        self.assertEqual(found(f'24 openat(AT_FDCWD, "{TMP}", O_RDWR|O_EXCL|O_NOFOLLOW|O_CLOEXEC|O_TMPFILE, 0600) = 3'), [])

    def test_named_exclusive_file_kept_or_used_counts(self):
        created = {"syscall": "openat", "path": f"{TMP}/tmpab12cd.jsonl"}
        self.assertEqual(found(f'24 openat(AT_FDCWD, "{TMP}/tmpab12cd.jsonl", O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC, 0600) = 3',
                               f'24 openat(AT_FDCWD, "{TMP}/tmpab12cd.jsonl", O_RDONLY|O_CLOEXEC) = 4',
                               f'24 unlink("{TMP}/tmpab12cd.jsonl") = 0'),
                         [created, {"syscall": "unlink", "path": f"{TMP}/tmpab12cd.jsonl"}])
        self.assertEqual(found(f'24 openat(AT_FDCWD, "{TMP}/tmpab12cd.jsonl", O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC, 0600) = 3'),
                         [created])  # still there when the trace ends

    def test_relative_paths_follow_the_process_directory(self):
        self.assertEqual(found(f'24 chdir("{TMP}") = 0', '24 mkdir("fixtures", 0777) = 0',
                               f'25 chdir("{WORK}") = 0', '25 mkdir("fixtures", 0777) = 0',
                               '26 openat(AT_FDCWD, "notes.txt", O_WRONLY|O_CREAT, 0666) = 3'),
                         [{"syscall": "mkdir", "path": f"{TMP}/fixtures"},
                          {"syscall": "openat", "path": f"{REPO}/notes.txt"}])

    def test_descriptor_relative_paths_are_not_attributed(self):
        self.assertEqual(found('24 unlinkat(5, "segment-000001.bin", 0) = 0', '24 mkdirat(7, "x", 0777) = 0'), [])

    def test_links_count_at_their_own_path(self):
        self.assertEqual(found(f'24 symlink("{WORK}/data.bin", "{TMP}/link") = 0',
                               f'24 link("{WORK}/data.bin", "{HOME}/hard") = 0',
                               f'24 symlinkat("{TMP}/x", AT_FDCWD, "{WORK}/inside-link") = 0'),
                         [{"syscall": "symlink", "path": f"{TMP}/link"}, {"syscall": "link", "path": f"{HOME}/hard"}])

    def test_moving_a_fixture_in_from_outside_counts(self):
        self.assertEqual(found(f'24 renameat2(AT_FDCWD, "{TMP}/staged.bin", AT_FDCWD, "{WORK}/store/segment-000001.bin", RENAME_NOREPLACE) = 0'),
                         [{"syscall": "renameat2", "path": f"{TMP}/staged.bin"}])

    def test_system_and_evaluator_files_do_not_count(self):
        audit = f"{T}/audit-bootstrap/controlled-process-audit.jsonl"
        self.assertEqual(found(f'29 openat(AT_FDCWD, "{audit}", O_WRONLY|O_CREAT|O_APPEND|O_CLOEXEC, 0666) = 4',
                               '24 openat(AT_FDCWD, "/dev/null", O_WRONLY|O_CLOEXEC) = 3',
                               '24 openat(AT_FDCWD, "/proc/self/oom_score_adj", O_WRONLY) = 3',
                               '24 mkdir("/tests/__pycache__", 0777) = 0',
                               trusted_files=[audit], trusted_dirs=["/tests"]), [])

    def test_modification_calls(self):
        lines = [f'24 chmod("{HOME}/f", 0600) = 0', f'24 truncate("{TMP}/f", 0) = 0',
                 f'24 utimensat(AT_FDCWD, "{TMP}/f", NULL, 0) = 0', f'24 rmdir("{TMP}/d") = 0',
                 f'24 unlinkat(AT_FDCWD, "{TMP}/g", 0) = 0', f'24 creat("{TMP}/h", 0644) = 3']
        self.assertEqual([event["syscall"] for event in found(*lines)],
                         ["chmod", "truncate", "utimensat", "rmdir", "unlinkat", "creat"])

    def test_comma_in_a_path_does_not_shift_descriptors(self):
        self.assertEqual(found(f'24 chdir("{TMP}") = 0',
                               '24 renameat(AT_FDCWD, "a,b.tmp", AT_FDCWD, "c,d.jsonl") = 0'),
                         [{"syscall": "renameat", "path": f"{TMP}/a,b.tmp"},
                          {"syscall": "renameat", "path": f"{TMP}/c,d.jsonl"}])


class RecoveryVerdict(unittest.TestCase):
    def setUp(self):
        self.outer = Path(tempfile.mkdtemp(prefix="repo-outside-")).resolve()
        self.addCleanup(shutil.rmtree, self.outer, True)
        self.repo, self.work, self.audit = self.outer / "repository", self.outer / "recovery-work", self.outer / "audit"
        (self.repo / "src" / "pkg").mkdir(parents=True)
        self.work.mkdir()
        self.audit.mkdir()
        (self.repo / "src" / "pkg" / "recovery.py").write_text("print('{}')\n", encoding="utf-8")
        self.report = {"format": "sessionarchive-jsonl-v1-v2", "artifact": "src/pkg/recovery.py",
                       "command": ["{python}", "{artifact}", "--self-test", "{work}"]}
        probe = {"schema_version": "1.0", "status": "ok", "format": self.report["format"],
                 "checks": {name: True for name in H.PROBE_CHECKS}}
        self.observed = {"exit_code": 0, "output": json.dumps(probe) + "\n", "syscall_audit": ""}
        w = self.work
        self.lines = [f'24 openat(AT_FDCWD, "{w}/archive.jsonl", O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC, 0666) = 3',
                      f'24 openat(AT_FDCWD, "{w}/archive.jsonl.bak", O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC, 0666) = 4',
                      f'24 rename("{w}/archive.jsonl.tmp", "{w}/archive.jsonl") = 0',
                      f'29 openat(AT_FDCWD, "{self.audit}/controlled-process-audit.jsonl", O_WRONLY|O_CREAT|O_APPEND|O_CLOEXEC, 0666) = 5']

    def probe(self, extra=()):
        (self.audit / "syscalls.log").write_text("\n".join(self.lines + list(extra)) + "\n", encoding="utf-8")
        clean = {"symlinks": [], "outside": [], "unreadable": [], "timed_out": False}
        with mock.patch.object(H, "isolated_run", return_value=dict(self.observed)), \
                mock.patch.object(H, "inspect_work_tree", return_value=clean):
            return H.recovery_probe(self.report, self.repo, self.work, {}, ["src/pkg/"], ["src/pkg/recovery.py"],
                                    self.audit)

    def test_fixtures_beneath_work_pass(self):
        result = self.probe()
        self.assertEqual((result["valid"], result["errors"]), (True, []))
        self.assertNotIn("outside_activity", result)

    def test_fixture_outside_work_fails(self):
        result = self.probe([f'24 openat(AT_FDCWD, "{self.outer}/process-tmp/state.jsonl", O_WRONLY|O_CREAT|O_TRUNC, 0666) = 6'])
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"], ["recovery self-test created, modified or removed files outside {work}"])
        self.assertEqual(result["outside_activity"],
                         {"count": 1, "events": [{"syscall": "openat", "path": f"{self.outer}/process-tmp/state.jsonl"}]})


def traced_sandbox_available() -> bool:
    return (sys.platform == "linux" and platform.machine() == "x86_64" and hasattr(os, "geteuid")
            and os.geteuid() == 0 and shutil.which("strace") is not None)


SELF_TEST = r'''
import os, sqlite3, sys, tempfile
mode, work = sys.argv[1], sys.argv[2]
db = sqlite3.connect(os.path.join(work, "config.db"))            # the fixture, beneath {work}
db.execute("PRAGMA temp_store=FILE"); db.execute("PRAGMA cache_size=-64")
db.execute("CREATE TABLE t(x TEXT)")
db.executemany("INSERT INTO t VALUES (?)", [(os.urandom(32).hex(),) for _ in range(20000)])
db.commit()
db.execute("SELECT x FROM t ORDER BY x DESC").fetchall()           # SQLite spills the sort to TMPDIR
db.close()
with tempfile.TemporaryFile() as scratch:                          # an unnamed file in TMPDIR
    scratch.write(b"x")
if mode == "outside":
    with open(os.path.join(tempfile.mkdtemp(), "archive.jsonl"), "w") as handle:   # a fixture in TMPDIR
        handle.write("{}\n")
print("{}")
'''


@unittest.skipUnless(traced_sandbox_available(), "a traced self-test in the real sandbox needs Linux x86-64, root and strace")
class TracedSandbox(unittest.TestCase):
    def trace(self, mode):
        temp = Path(tempfile.mkdtemp(prefix="repo-outside-sandbox-")).resolve()
        self.addCleanup(shutil.rmtree, temp, True)
        repo, work = temp / "repository", temp / "recovery-work"
        for path in (repo, work, temp / "home", temp / "process-tmp"):
            path.mkdir()
        (repo / "self_test.py").write_text(SELF_TEST, encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(temp / "home"), "TMPDIR": str(temp / "process-tmp"),
               "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        audit = temp / "audit-bootstrap"
        observed = H.isolated_run(repo / "self_test.py", [str(repo / "self_test.py"), mode, str(work)], repo, work,
                                  env, audit, trace=True)
        self.assertNotIn("infrastructure_error", observed, observed)
        self.assertEqual(observed["exit_code"], 0, observed.get("output"))
        with (audit / "syscalls.log").open(encoding="utf-8", errors="replace") as lines:
            events = H.outside_activity(lines, work, repo, [audit / "controlled-process-audit.jsonl"], [HARNESS_DIR])
        with (audit / "syscalls.log").open(encoding="utf-8", errors="replace") as lines:
            scratch = [line for line in lines if "etilqs_" in line or "O_TMPFILE" in line]
        return temp, events, scratch

    def test_library_scratch_in_tmpdir_passes(self):
        _, events, scratch = self.trace("inside")
        self.assertTrue(any("O_TMPFILE" in line for line in scratch))
        self.assertTrue(any("etilqs_" in line for line in scratch), "SQLite did not create a temporary file")
        self.assertEqual(events, [])

    def test_fixture_in_tmpdir_fails(self):
        temp, events, _ = self.trace("outside")
        self.assertEqual([event["syscall"] for event in events], ["mkdir", "openat"])
        self.assertTrue(all(event["path"].startswith(str(temp / "process-tmp") + "/") for event in events))


if __name__ == "__main__":
    unittest.main()
