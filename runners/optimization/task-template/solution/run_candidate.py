#!/usr/bin/env python3
"""Run one frozen Candidate case and record trusted execution evidence.

The Candidate runs as an unprivileged user (no new privileges) with write access only to its output
directory, its run directory, its working directory and a private home. When it exits or times out,
every process of that user is killed, not only its process group, so nothing the Candidate started can
change its outputs afterwards. Only then is the evidence written, by root, into a directory the
Candidate could never write.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# nobody:nogroup in the pinned Ubuntu image; no other process in the Candidate container runs as it.
CANDIDATE_UID = 65534
CANDIDATE_GID = 65534
PR_SET_NO_NEW_PRIVS = 38
TERMINATION_ROUNDS = 50


def digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if path.is_file() and not path.is_symlink():
            h.update(b"F" + path.relative_to(root).as_posix().encode() + path.read_bytes())
    return h.hexdigest()


def load_credentials(path: Path | None) -> dict[str, str]:
    """Load a small dotenv file without exposing its values in evidence."""
    values: dict[str, str] = {}
    if path is None or not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not key.replace("_", "a").isalnum() or key[0].isdigit():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def redact_bytes(data: bytes, secrets: tuple[bytes, ...]) -> tuple[bytes, bool]:
    redacted = data
    leaked = False
    for secret in secrets:
        if secret and secret in redacted:
            leaked = True
            redacted = redacted.replace(secret, b"[REDACTED_RESOURCE_SECRET]")
    return redacted, leaked


def remove_path(path: Path) -> None:
    """Remove whatever is at path (file, symlink or directory) without following symlinks."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def write_new(path: Path, data: bytes) -> None:
    """Write a fresh regular file: an entry planted at path (symlink, hard link, directory) is replaced, never followed."""
    remove_path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def sanitize_file(path: Path, secrets: tuple[bytes, ...]) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    redacted, leaked = redact_bytes(path.read_bytes(), secrets)
    if leaked:
        write_new(path, redacted)
    return leaked


def chown_tree(root: Path, uid: int, gid: int) -> None:
    os.lchown(root, uid, gid)
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            os.lchown(os.path.join(current, name), uid, gid)


def trusted_directory(path: Path) -> None:
    """A fresh root-owned directory that only root can write."""
    if os.path.lexists(path):
        remove_path(path)
    path.mkdir(parents=True, mode=0o755)
    os.chown(path, 0, 0)
    os.chmod(path, 0o755)


def candidate_directory(path: Path, uid: int, gid: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    chown_tree(path, uid, gid)
    os.chmod(path, 0o755)


def readable_by(root: Path, uid: int, gid: int) -> bool:
    """Whether uid:gid can read every file and enter every directory of root."""
    def allowed(st: os.stat_result, directory: bool) -> bool:
        need = 0o5 if directory else 0o4
        if st.st_uid == uid:
            return (st.st_mode >> 6) & need == need
        if st.st_gid == gid:
            return (st.st_mode >> 3) & need == need
        return st.st_mode & need == need

    for current, dirs, files in os.walk(root):
        if not allowed(os.stat(current), True):
            return False
        for name in files:
            full = os.path.join(current, name)
            if os.path.islink(full):
                continue
            if not allowed(os.stat(full), False):
                return False
    return True


def readable_view(source: Path, uid: int, gid: int) -> Path:
    """source itself when uid:gid can read it, else a root-owned copy that it can read but not change."""
    if readable_by(source, uid, gid):
        return source
    parent = Path(tempfile.mkdtemp(prefix="agentswe-readable-"))
    os.chmod(parent, 0o755)
    destination = parent / source.name
    shutil.copytree(source, destination, symlinks=True)
    for current, dirs, files in os.walk(destination):
        os.chmod(current, 0o755)
        for name in files:
            full = os.path.join(current, name)
            if os.path.islink(full):
                continue
            os.chmod(full, 0o755 if os.stat(full).st_mode & 0o111 else 0o644)
    return destination


def user_processes(uid: int, proc: Path = Path("/proc")) -> list[int]:
    """Live (not zombie) processes whose real, effective, saved or filesystem uid is uid."""
    pids: list[int] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            status = (entry / "status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        state = ""
        uids: list[int] = []
        for line in status.splitlines():
            if line.startswith("State:"):
                parts = line.split()
                state = parts[1] if len(parts) > 1 else ""
            elif line.startswith("Uid:"):
                uids = [int(value) for value in line.split()[1:5]]
        if uid in uids and state not in {"Z", "X"}:
            pids.append(int(entry.name))
    return pids


def kill_all_as(uid: int, gid: int) -> None:
    """SIGKILL every process uid may signal: kill(-1) from a child that has become uid (it spares only itself)."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            try:
                os.kill(-1, signal.SIGKILL)
            except ProcessLookupError:
                pass
            code = 0
        finally:
            os._exit(code)
    os.waitpid(pid, 0)


def terminate_candidate(uid: int, gid: int) -> bool:
    """Kill every process of the Candidate user, including ones that left its session; True when none is left."""
    for _ in range(TERMINATION_ROUNDS):
        if not user_processes(uid):
            return True
        kill_all_as(uid, gid)
        time.sleep(0.1)
    return not user_processes(uid)


def no_new_privileges():
    prctl = ctypes.CDLL(None, use_errno=True).prctl

    def preexec() -> None:
        if prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS) failed")

    return preexec


def runtime_usable_by(uid: int, gid: int) -> bool:
    """The locked runtime Python starts and imports its standard library as the Candidate user."""
    probe = subprocess.run(
        [sys.executable, "-c", "import json, ssl, urllib.request"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/",
        user=uid, group=gid, extra_groups=[], timeout=120, check=False,
    )
    return probe.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--submission", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, default=Path("/workspace"))
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()
    if os.geteuid() != 0 or not sys.platform.startswith("linux"):
        raise SystemExit("run_candidate.py must start as root on Linux to run the Candidate as an unprivileged user")
    uid, gid = CANDIDATE_UID, CANDIDATE_GID
    if user_processes(uid):
        raise SystemExit(f"uid {uid} already has processes in this container; it must be reserved for the Candidate")
    trusted_directory(args.evidence_dir)
    candidate_directory(args.output, uid, gid)
    candidate_directory(args.run_dir, uid, gid)
    candidate_directory(args.workdir, uid, gid)
    home = Path(tempfile.mkdtemp(prefix="agentswe-candidate-home-"))
    candidate_directory(home, uid, gid)
    os.chmod(home, 0o700)
    if not runtime_usable_by(uid, gid):
        raise SystemExit(f"the runtime Python cannot run as uid {uid}; check the permissions of its mounted prefix")
    before = digest(args.submission)
    # /submission and the case are read-only mounts; one the Candidate user cannot read is served from a root-owned copy.
    submission_view = readable_view(args.submission, uid, gid)
    case_view = readable_view(args.case, uid, gid)
    command = [sys.executable, str(submission_view / "run_harness.py"), "--input", str(case_view / "input.jsonl"), "--output", str(args.output / "predictions.jsonl"), "--run-dir", str(args.run_dir)]
    credential_path = os.environ.get("HARNESS_CREDENTIAL_FILE")
    credentials = load_credentials(Path(credential_path) if credential_path else None)
    secrets = tuple(
        value.encode("utf-8") for value in credentials.values() if value
    )
    candidate_env = os.environ.copy()
    candidate_env.update(credentials)
    candidate_env.update({"HOME": str(home), "USER": "nobody", "LOGNAME": "nobody"})
    timed_out = False
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=candidate_env,
        cwd=args.workdir,
        start_new_session=True,
        user=uid,
        group=gid,
        extra_groups=[],
        preexec_fn=no_new_privileges(),
    )
    try:
        stdout, _ = process.communicate(timeout=args.timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout = b""
    # Nothing the Candidate started may outlive this point: the outputs are final from here on.
    processes_terminated = terminate_candidate(uid, gid)
    if timed_out:
        try:
            stdout, _ = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            stdout = b""
    exit_code = 124 if timed_out else process.returncode
    stdout_bytes, stdout_leak = redact_bytes(stdout or b"", secrets)
    write_new(args.run_dir / "stdout.log", stdout_bytes)
    prediction_leak = sanitize_file(args.output / "predictions.jsonl", secrets)
    report_leak = sanitize_file(args.run_dir / "run_report.json", secrets)
    submission_after = digest(args.submission)
    if submission_view != args.submission:
        served = digest(submission_view)
        if served != before:
            submission_after = served
    evidence = {
        "schema_version": "1.3", "case_id": args.case_id, "exit_code": exit_code, "timed_out": timed_out,
        "submission_digest_before": before, "submission_digest_after": submission_after,
        "predictions": str(args.output / "predictions.jsonl"), "credentials_injected": bool(credentials),
        "credential_leak_detected": stdout_leak or prediction_leak or report_leak,
        "process_logs_secret_redacted": True, "resource_mode": os.environ.get("HARNESS_RESOURCE_MODE"),
        "resource_evidence_owner": "harbor-sidecar-collect",
        "candidate_uid": uid, "candidate_gid": gid, "candidate_processes_terminated": processes_terminated,
        "submission_served_from_copy": submission_view != args.submission,
        "evidence_writer": "root-after-candidate-termination",
    }
    # The directory may have been swapped through a writable ancestor while the Candidate ran; rebuild it if so.
    st = os.lstat(args.evidence_dir) if os.path.lexists(args.evidence_dir) else None
    if st is None or not os.path.isdir(args.evidence_dir) or os.path.islink(args.evidence_dir) or st.st_uid != 0:
        trusted_directory(args.evidence_dir)
    write_new(args.evidence_dir / "candidate_evidence.json", (json.dumps(evidence, indent=2) + "\n").encode("utf-8"))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
