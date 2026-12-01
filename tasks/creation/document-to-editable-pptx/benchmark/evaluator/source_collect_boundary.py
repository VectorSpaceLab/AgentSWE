"""Bounded worker process for the PPTX independent source review (source_research.collect).

Public-source retrieval and PDF parsing run in a child process with its own process group, an address-space limit and
a wall-clock limit; rendering and the rest of evaluation staging stay in the calling process. The child writes into a
scratch directory, and its source files are moved into the evidence directory only after it returns a complete
result. A worker that fails or runs out of time publishes nothing, and every declared source is then reported as an
unverified lead.
"""
import argparse
import ctypes
import importlib.util
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

MEMORY_BYTES = 4 * 1024**3
TIMEOUT_SECONDS = 7200
# The worker stops starting new retrievals this long before the wall-clock limit, so it can still return what it read.
STOP_MARGIN_SECONDS = 600
PR_SET_PDEATHSIG = 1


def _module(path):
    spec = importlib.util.spec_from_file_location('pptx_source_collect_reader', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _worker(request_path, result_path):
    request = json.loads(Path(request_path).read_text())

    def terminate_group(*unused):
        os.killpg(os.getpgrp(), signal.SIGKILL)

    signal.signal(signal.SIGTERM, terminate_group)
    if sys.platform.startswith('linux'):
        # The worker and its parser child die with the calling process.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), 'PR_SET_PDEATHSIG failed')
    if os.getppid() != request['parent_pid']:
        terminate_group()
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    bound = min(value for value in (soft, hard, MEMORY_BYTES) if value != resource.RLIM_INFINITY)
    try:
        resource.setrlimit(resource.RLIMIT_AS, (bound, bound))
    except (ValueError, OSError):
        if sys.platform.startswith('linux'):
            raise
    reader = _module(request['reader'])
    result = reader._collect_local(Path(request['case_dir']), Path(request['candidate_output']),
                                   Path(request['evidence_root']), deadline_seconds=request['deadline_seconds'])
    Path(result_path).write_text(json.dumps(result, ensure_ascii=False))


def collect(reader, case_dir, candidate_output, evidence_root, seeds, timeout_seconds=TIMEOUT_SECONDS):
    evidence_root = Path(evidence_root)
    with tempfile.TemporaryDirectory(dir=evidence_root.parent, prefix='.source-collect-') as scratch:
        scratch = Path(scratch)
        work = scratch / 'evidence'
        work.mkdir()
        request, response = scratch / 'request.json', scratch / 'response.json'
        request.write_text(json.dumps({
            'reader': str(Path(reader).resolve()), 'case_dir': str(Path(case_dir).resolve()),
            'candidate_output': str(Path(candidate_output).resolve()), 'evidence_root': str(work),
            'parent_pid': os.getpid(),
            'deadline_seconds': timeout_seconds - min(STOP_MARGIN_SECONDS, timeout_seconds / 2),
        }))
        timed_out = False
        with (scratch / 'worker.log').open('wb') as log:
            process = subprocess.Popen(
                [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--request', str(request),
                 '--response', str(response)],
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
        if not timed_out and process.returncode == 0 and response.is_file():
            result = json.loads(response.read_text())
            sources, destination = work / 'independent_sources', evidence_root / 'independent_sources'
            if sources.exists():
                if destination.exists():
                    raise RuntimeError('independent source evidence destination already exists')
                sources.replace(destination)
            return result
    # Scratch files, including anything the worker fetched, are gone: no body, text or claim support is established.
    reason = 'source collection worker timeout' if timed_out else 'source collection worker failed'
    return {
        'mode': 'independent-public-retrieval',
        'retrieval_calls': None,
        'retrieval_calls_status': 'unknown; worker did not produce a complete accounting result',
        'records': [{'url': url, 'independently_retrieved': False,
                     'access_status': 'unavailable_or_incomplete; not evidence for a claim',
                     'error': 'SourceCollectionIncomplete', 'retrieval_note': reason} for url in seeds],
        'collection_incomplete': True,
        'collection_worker': {'exit_code': process.returncode, 'timed_out': timed_out,
                              'memory_limit_kind': 'RLIMIT_AS', 'memory_bytes': MEMORY_BYTES},
        'evaluator_unreachable_sources': len(seeds),
        'evaluator_egress_note': 'the evaluator could not complete its independent source review; treat every declared '
                                 'source as an unverified lead, not as evidence against the deck' if seeds else None,
        'instructions': 'Independent collection did not finish. Every declared source remains an unverified lead; no '
                        'body, extracted text or source support was established by this worker.',
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--request', required=True)
    parser.add_argument('--response', required=True)
    arguments = parser.parse_args()
    _worker(arguments.request, arguments.response)
