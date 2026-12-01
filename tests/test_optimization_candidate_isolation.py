"""The Optimization Candidate run is isolated: no internet, and no way to change its outputs or its evidence after it ends
(stdlib unittest; docker, Harbor and root are faked or the test is skipped).

Network: every Candidate is attached to an internal Docker network whose bridge carries no host address. BrowseComp's
Candidate already was on an internal network (only the resource broker is reachable), but Docker gives the host an
address on an internal bridge, so host services listening on all interfaces stayed reachable; the TerminalBench, tau3,
PinchBench and OSWorld Candidates only write an agent specification for the trusted controller, and their network had a
route out.

Evidence: run_candidate.py runs the Candidate as an unprivileged user, kills every process of that user (a child that
left the Candidate's session included) and only then writes the evidence, as root, into a directory the Candidate
cannot write. The host takes the evidence from that directory only, removes the Candidate's own copies of the names it
adds from trusted sources and every symlink, and fails closed when the evidence is missing or does not attest the
termination."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
OPT = ROOT / "runners" / "optimization"
BROWSECOMP = "browsecomp-search-agent-optimization-v1"
TAU3 = "tau3-tool-agent-optimization-v1"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_adapter(home: str):
    with mock.patch.dict(os.environ, {"AGENTSWE_HOME": home}):
        return load(OPT / "adapter.py", "ox_candidate_isolation_adapter")


class CandidateNetworkTest(unittest.TestCase):
    def stage(self, benchmark_id: str) -> tuple[list[dict], dict]:
        with tempfile.TemporaryDirectory() as home:
            adapter = load_adapter(home)
            root = Path(home)
            benchmark = root / "benchmark"
            case = benchmark / "test_cases" / "test_001"
            case.mkdir(parents=True)
            (case / "input.md").write_text("# case\n", encoding="utf-8")
            candidate = root / "candidate"
            candidate.mkdir()
            credential = root / "broker.env"
            credential.write_text("AGENTSWE_RUNTIME_MODEL=runtime-model\n", encoding="utf-8")
            calls: list[dict] = []

            def provision(*, network_key, ordinal, subnet, internal=False):
                calls.append({"ordinal": ordinal, "internal": internal})
                name = f"net-{ordinal}"
                return {"external": True, "name": name}, {"name": name, "internal": internal}

            with mock.patch.object(adapter, "allocate_compose_subnets", return_value=("198.18.0.0/28", "198.18.0.16/28", "198.18.0.32/28")), \
                    mock.patch.object(adapter, "provision_compose_network", side_effect=provision):
                task_dir = adapter.stage_candidate_task(
                    benchmark_id=benchmark_id, benchmark=benchmark, candidate=candidate, case_id="test_001",
                    task_root=root / "tasks", candidate_digest="0" * 64,
                    credential_file=credential if benchmark_id == BROWSECOMP else None,
                )
            compose = json.loads((task_dir / "environment" / "docker-compose.yaml").read_text(encoding="utf-8"))
            return calls, compose

    def test_native_benchmark_candidate_network_is_internal(self):
        calls, compose = self.stage(TAU3)
        self.assertEqual(calls[0], {"ordinal": 0, "internal": True})
        self.assertEqual(compose["networks"]["default"], {"external": True, "name": "net-0"})
        self.assertNotIn("networks", compose["services"]["main"])

    def test_browsecomp_candidate_reaches_only_the_broker_network(self):
        calls, compose = self.stage(BROWSECOMP)
        self.assertEqual(calls[0], {"ordinal": 0, "internal": True})
        self.assertEqual(compose["services"]["main"]["networks"], ["candidate-private"])
        self.assertEqual(compose["networks"]["candidate-private"], {"external": True, "name": "net-0"})


class InternalNetworkHasNoHostAddressTest(unittest.TestCase):
    """An --internal network still gives the host an address on its bridge; the Candidate must not reach the host."""

    def provision(self, internal: bool, inspected_options: dict[str, str]):
        with tempfile.TemporaryDirectory() as home:
            adapter = load_adapter(home)
            created: list[list[str]] = []

            def fake_run(command, **kwargs):
                if command[:3] == ["docker", "network", "create"]:
                    created.append(command)
                    return subprocess.CompletedProcess(command, 0, stdout="id\n", stderr="")
                if command[:3] == ["docker", "network", "inspect"]:
                    if not created:
                        return subprocess.CompletedProcess(command, 1, stdout="", stderr="Error: No such network")
                    details = [{"Internal": internal, "Options": inspected_options,
                                "IPAM": {"Config": [{"Subnet": "198.18.0.0/28"}]}}]
                    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(details), stderr="")
                raise AssertionError(command)

            with mock.patch.object(adapter.subprocess, "run", side_effect=fake_run):
                result = adapter.provision_compose_network(network_key="k", ordinal=0, subnet="198.18.0.0/28", internal=internal)
            return created, result

    def test_internal_network_is_created_without_a_host_address(self):
        created, (_, evidence) = self.provision(True, {"com.docker.network.bridge.inhibit_ipv4": "true"})
        self.assertIn("--internal", created[0])
        self.assertIn("com.docker.network.bridge.inhibit_ipv4=true", created[0])
        self.assertTrue(evidence["host_address_inhibited"])

    def test_internal_network_with_a_host_address_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "contract mismatch"):
            self.provision(True, {})

    def test_public_network_is_unchanged(self):
        created, (_, evidence) = self.provision(False, {})
        self.assertNotIn("--internal", created[0])
        self.assertFalse(any("inhibit_ipv4" in part for part in created[0]))
        self.assertFalse(evidence["host_address_inhibited"])


class CollectCandidateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapter = load_adapter(self.tmp.name)
        self.job = Path(self.tmp.name) / "job"
        self.trial = self.job / "test_001__abc"
        (self.trial / "verifier").mkdir(parents=True)
        (self.job / "result.json").write_text(json.dumps({"stats": {"n_errored_trials": 0}}), encoding="utf-8")
        (self.trial / "verifier" / "score_contract.json").write_text(json.dumps({"score": 100, "contract_valid": True}), encoding="utf-8")
        self.output = self.trial / "artifacts/logs/artifacts/candidate_output"
        self.output.mkdir(parents=True)
        (self.output / "predictions.jsonl").write_text('{"id": "test_001"}\n', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def evidence(self, **overrides) -> Path:
        path = self.trial / "artifacts/logs/artifacts/candidate_evidence/candidate_evidence.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        value = {"case_id": "test_001", "exit_code": 0, "timed_out": False, "candidate_uid": 65534,
                 "candidate_processes_terminated": True}
        value.update(overrides)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_trusted_evidence_replaces_planted_copies_and_symlinks_are_dropped(self):
        self.evidence()
        planted = {"case_id": "test_001", "exit_code": 0, "candidate_processes_terminated": True, "planted": True}
        (self.output / "candidate_execution_evidence.json").write_text(json.dumps(planted), encoding="utf-8")
        (self.output / "resource_evidence.json").write_text(json.dumps({"resource_mode": None}), encoding="utf-8")
        (self.output / "nested").mkdir()
        os.symlink("/etc/hosts", self.output / "nested" / "hosts")
        os.symlink("/etc", self.output / "etc")
        self.adapter.collect_candidate(self.job, ("test_001",), "0" * 64)
        copied = json.loads((self.output / "candidate_execution_evidence.json").read_text(encoding="utf-8"))
        self.assertNotIn("planted", copied)
        self.assertEqual(copied["candidate_uid"], 65534)
        # No sidecar evidence was collected, so the Candidate's file is gone instead of standing in for it.
        self.assertFalse(os.path.lexists(self.output / "resource_evidence.json"))
        self.assertFalse(os.path.lexists(self.output / "nested" / "hosts"))
        self.assertFalse(os.path.lexists(self.output / "etc"))
        self.assertTrue((self.output / "predictions.jsonl").is_file())

    def test_missing_or_unattested_evidence_is_a_replayable_infrastructure_failure(self):
        legacy = self.trial / "artifacts/logs/artifacts/candidate_run/candidate_evidence.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({"case_id": "test_001", "candidate_processes_terminated": True}), encoding="utf-8")
        for overrides in (None, {"candidate_processes_terminated": False}, {"case_id": "test_002"}):
            if overrides is not None:
                self.evidence(**overrides)
            with self.assertRaises(RuntimeError) as raised:
                self.adapter.collect_candidate(self.job, ("test_001",), "0" * 64)
            self.assertTrue(self.adapter.is_infrastructure_error(raised.exception), raised.exception)

    def test_symlinked_output_directory_becomes_empty(self):
        self.evidence()
        real = Path(self.tmp.name) / "host-dir"
        real.mkdir()
        (real / "predictions.jsonl").write_text('{"id": "test_001"}\n', encoding="utf-8")
        import shutil
        shutil.rmtree(self.output)
        os.symlink(real, self.output)
        self.adapter.collect_candidate(self.job, ("test_001",), "0" * 64)
        self.assertFalse(self.output.is_symlink())
        self.assertFalse((self.output / "predictions.jsonl").exists())
        self.assertTrue((real / "predictions.jsonl").is_file())


class CandidateVerifierTest(unittest.TestCase):
    def run_verifier(self, evidence: dict) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
            (root / "out").mkdir()
            (root / "out" / "predictions.jsonl").write_text('{"id": "test_001"}\n', encoding="utf-8")
            subprocess.run([
                sys.executable, str(OPT / "task-template/tests/verify_candidate.py"), "--case-id", "test_001",
                "--candidate-evidence", str(root / "evidence.json"), "--resource-evidence", str(root / "missing.json"),
                "--predictions", str(root / "out" / "predictions.jsonl"), "--verifier-dir", str(root / "verifier"),
                "--candidate-digest", "d",
            ], check=True)
            return json.loads((root / "verifier" / "score_contract.json").read_text(encoding="utf-8"))

    def base(self) -> dict:
        return {"case_id": "test_001", "exit_code": 0, "timed_out": False, "submission_digest_before": "d",
                "submission_digest_after": "d", "candidate_uid": 65534, "candidate_processes_terminated": True}

    def test_attested_isolated_run_is_valid(self):
        self.assertTrue(self.run_verifier(self.base())["contract_valid"])

    def test_root_run_or_surviving_processes_are_invalid(self):
        for overrides in ({"candidate_uid": 0}, {"candidate_uid": None}, {"candidate_processes_terminated": False},
                          {"candidate_processes_terminated": None}):
            evidence = {**self.base(), **overrides}
            contract = self.run_verifier(evidence)
            self.assertFalse(contract["contract_valid"], overrides)


class BrowseCompEvalEvidenceTest(unittest.TestCase):
    def run_eval(self, files: dict[str, dict]) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "candidate-output"
            out.mkdir()
            (out / "predictions.jsonl").write_text('{"id": "test_001", "response": "x"}\n', encoding="utf-8")
            for name, value in files.items():
                (out / name).write_text(json.dumps(value), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "OPENAI_", "GATEWAY_", "BROWSECOMP_"))}
            subprocess.run([
                sys.executable, str(OPT / "eval-template/solution/run_eval.py"), "--benchmark-id", BROWSECOMP,
                "--case-id", "test_001", "--predictions", str(out / "predictions.jsonl"), "--output", str(root / "eval"),
            ], check=True, env=env, timeout=60)
            return json.loads((root / "eval" / "eval_result.json").read_text(encoding="utf-8"))

    def test_missing_broker_evidence_is_infrastructure_not_an_unchecked_judgement(self):
        result = self.run_eval({"candidate_execution_evidence.json": {"case_id": "test_001", "exit_code": 0,
                                                                       "candidate_processes_terminated": True}})
        self.assertTrue(result["infrastructure_failure"])
        self.assertEqual(result["score"], 0)
        self.assertIn("Harbor-collected broker evidence missing", result["errors"])

    def test_unattested_termination_is_infrastructure(self):
        result = self.run_eval({
            "resource_evidence.json": {"resource_mode": "brokered-v1", "case_id": "test_001"},
            "candidate_execution_evidence.json": {"case_id": "test_001", "exit_code": 0,
                                                  "candidate_processes_terminated": False},
        })
        self.assertTrue(result["infrastructure_failure"])
        self.assertIn("candidate processes were not all terminated before the evidence was written", result["errors"])


class RunCandidateHelpersTest(unittest.TestCase):
    def setUp(self):
        self.module = load(OPT / "task-template/solution/run_candidate.py", "ox_run_candidate")
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_processes_reads_every_uid_field_and_skips_zombies(self):
        proc = self.root / "proc"
        rows = {
            "10": ("S (sleeping)", "65534\t65534\t65534\t65534"),
            "11": ("Z (zombie)", "65534\t65534\t65534\t65534"),
            "12": ("R (running)", "0\t0\t0\t0"),
            "13": ("S (sleeping)", "0\t0\t65534\t0"),
        }
        for pid, (state, uids) in rows.items():
            (proc / pid).mkdir(parents=True)
            (proc / pid / "status").write_text(f"Name:\tx\nState:\t{state}\nUid:\t{uids}\n", encoding="utf-8")
        (proc / "self").mkdir()
        self.assertEqual(sorted(self.module.user_processes(65534, proc)), [10, 13])

    def test_write_new_replaces_a_planted_symlink_without_following_it(self):
        victim = self.root / "victim.json"
        victim.write_text("keep", encoding="utf-8")
        target = self.root / "evidence.json"
        os.symlink(victim, target)
        self.module.write_new(target, b"trusted")
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), b"trusted")

    def test_unreadable_submission_is_served_from_a_readable_copy(self):
        uid = os.getuid() + 12345
        gid = os.getgid() + 12345
        source = self.root / "submission"
        (source / "pkg").mkdir(parents=True)
        (source / "run_harness.py").write_text("print('x')\n", encoding="utf-8")
        (source / "pkg" / "private.py").write_text("SECRET = 1\n", encoding="utf-8")
        os.chmod(source / "pkg" / "private.py", 0o600)
        self.assertFalse(self.module.readable_by(source, uid, gid))
        with mock.patch.object(self.module.tempfile, "mkdtemp", return_value=str(self.root / "view")):
            (self.root / "view").mkdir()
            view = self.module.readable_view(source, uid, gid)
        self.assertNotEqual(view, source)
        self.assertEqual(stat.S_IMODE(os.stat(view / "pkg" / "private.py").st_mode), 0o644)
        self.assertTrue(self.module.readable_by(view, uid, gid))
        self.assertEqual(self.module.digest(view), self.module.digest(source))
        os.chmod(source / "pkg" / "private.py", 0o644)
        self.assertEqual(self.module.readable_view(source, uid, gid), source)

    def test_refuses_to_run_the_candidate_without_root(self):
        if os.geteuid() == 0 and sys.platform.startswith("linux"):
            self.skipTest("runs as root on Linux")
        argv = ["run_candidate.py", "--submission", str(self.root), "--case", str(self.root), "--output", str(self.root / "o"),
                "--run-dir", str(self.root / "r"), "--evidence-dir", str(self.root / "e"), "--case-id", "test_001"]
        with mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as raised:
            self.module.main()
        self.assertIn("must start as root", str(raised.exception))
        self.assertFalse((self.root / "e").exists())


if __name__ == "__main__":
    unittest.main()
