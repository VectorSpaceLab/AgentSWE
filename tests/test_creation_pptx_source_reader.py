"""Creation PPTX: the evaluator's independent source review reads every declared source in full and refuses only a
source it cannot read (stdlib unittest; fake HTTP responses and a stub pdftotext, no network).

benchmark/evaluator/source_research.py used to read at most 12 MB per source and raised on a larger body, on a
PDF that pdftotext could not parse, or on more than 40 declared URLs; any of these aborted the whole evaluation
staging. The public resource policy (input/04_resources.md) forbids fixed PDF byte limits and sets no limit on how many
sources a deck cites. Now a PDF is streamed to disk through EOF with Content-Length and SHA-256 checks (non-PDF bodies
keep the 12 MB bound), a source that fails is recorded as not independently retrieved while the others continue, every
declared URL is reviewed, and collection runs in a bounded worker process (source_collect_boundary.py)."""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
EVALUATOR = ROOT / "tasks" / "creation" / "document-to-editable-pptx" / "benchmark" / "evaluator"


def load(name: str, path: Path):
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no bytecode in the task tree
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = saved


research = load("pptx_source_research_test", EVALUATOR / "source_research.py")
boundary = load("pptx_source_collect_boundary_test", EVALUATOR / "source_collect_boundary.py")


class Response:
    def __init__(self, body: bytes, mime: str = "application/pdf", declared: int | None = None, fault=None):
        self.stream, self.fault, self.status = io.BytesIO(body), fault, 200
        self.headers = {"Content-Type": mime}
        if declared is not None:
            self.headers["Content-Length"] = str(declared)

    def read(self, size: int) -> bytes:
        assert 0 < size <= research.READ_CHUNK_BYTES
        if self.fault is not None and self.stream.tell() >= research.READ_CHUNK_BYTES:
            raise self.fault
        return self.stream.read(size)

    def geturl(self) -> str:
        return "https://public.example/source"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)

    def open(self, request, timeout):
        return next(self.responses)


LARGE_PDF = b"%PDF-1.7\n" + b"0" * (13 * 1024 * 1024) + b"\n%%EOF\n"
HTML = b"<html><body><p>independent secondary source</p></body></html>"


class SourceReader(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.case, self.output, self.evidence = self.root / "case", self.root / "output", self.root / "evidence"
        for path in (self.case / "assets", self.output, self.evidence):
            path.mkdir(parents=True)
        (self.case / "input.md").write_text("Research request with authorized public sources.\n")
        prefix = self.root / "trusted"
        (prefix / "bin").mkdir(parents=True)
        tool = prefix / "bin" / "pdftotext"  # stands in for the trusted runtime's parser
        tool.write_text("#!/bin/sh\ntail -c 7 \"$2\" | grep -q '%%EOF' && echo 'parsed PDF text' && exit 0\nexit 1\n")
        tool.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"AGENTSWE_TRUSTED_ENV_PREFIX": str(prefix)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def manifest(self, count: int) -> None:
        sources = [{"id": f"S{i}", "url_or_path": f"https://public.example/{i}"} for i in range(count)]
        (self.output / "source_manifest.json").write_text(json.dumps({"sources": sources}))

    def collect(self, responses, **kwargs):
        with mock.patch.object(research, "public_url", lambda url: url), \
                mock.patch.object(research.urllib.request, "build_opener", lambda *a: Opener(responses)):
            return research._collect_local(self.case, self.output, self.evidence, **kwargs)

    def test_pdf_larger_than_12_mb_is_read_to_eof(self):
        self.manifest(1)
        result = self.collect([Response(LARGE_PDF, declared=len(LARGE_PDF))])
        record = result["records"][0]
        self.assertTrue(record["independently_retrieved"])
        data = (self.evidence / record["file"]).read_bytes()
        self.assertEqual(data, LARGE_PDF)
        self.assertEqual(record["sha256"], hashlib.sha256(LARGE_PDF).hexdigest())
        self.assertEqual(record["body_bytes"], len(LARGE_PDF))
        self.assertEqual(record["text"].strip(), "parsed PDF text")
        self.assertEqual(list((self.evidence / "independent_sources").glob("*.part")), [])

    def test_a_failing_source_is_refused_and_the_others_continue(self):
        failures = [
            Response(LARGE_PDF[:-4096], declared=len(LARGE_PDF)),                      # truncated body
            Response(LARGE_PDF, fault=http.client.IncompleteRead(b"", 10)),            # broken stream
            Response(b"<html>" + b"x" * 12_000_001, mime="text/html"),                 # non-PDF over the bound
            Response(b"%PDF-broken", declared=11),                                     # parser failure
        ]
        self.manifest(len(failures) + 1)
        result = self.collect(failures + [Response(HTML, mime="text/html", declared=len(HTML))])
        records = result["records"]
        for record in records[:-1]:
            self.assertFalse(record["independently_retrieved"])
            self.assertEqual(record["access_status"], "unavailable_or_incomplete; not evidence for a claim")
            self.assertNotIn("file", record)
            self.assertNotIn("text", record)
        self.assertTrue(records[-1]["independently_retrieved"])
        self.assertIn("independent secondary source", records[-1]["text"])
        self.assertEqual(result["evaluator_unreachable_sources"], len(failures))
        self.assertEqual(sorted(p.name for p in (self.evidence / "independent_sources").iterdir()), [f"{len(failures)}.html"])

    def test_more_than_40_declared_sources_are_all_reviewed(self):
        self.manifest(45)
        with mock.patch.object(research, "public_url", side_effect=ValueError("not public")):
            result = research._collect_local(self.case, self.output, self.evidence)
        self.assertEqual(len(result["records"]), 45)
        self.assertTrue(all(r["access_status"] == "unsafe_source_not_fetched" for r in result["records"]))

    def test_sources_past_the_time_budget_are_unverified_leads(self):
        self.manifest(3)
        result = self.collect([], deadline_seconds=-1)
        self.assertEqual(result["retrieval_calls"], 0)
        self.assertEqual(result["evaluator_unreachable_sources"], 3)
        self.assertTrue(all(r["error"] == "EvaluatorTimeBudget" and not r["independently_retrieved"] for r in result["records"]))

    def test_closed_corpus_starts_no_worker(self):
        (self.case / "input.md").write_text("This is a closed-corpus assignment.\n")
        with mock.patch("importlib.util.spec_from_file_location", side_effect=AssertionError("worker started")):
            self.assertEqual(research.collect(self.case, self.output, self.evidence)["mode"], "closed-corpus")


STUB_READER = """from pathlib import Path
import time

def _collect_local(case, output, evidence, deadline_seconds=None):
    mode = (case / 'input.md').read_text().strip()
    if mode == 'fail':
        raise MemoryError('stub resource failure')
    if mode == 'slow':
        time.sleep(30)
    root = evidence / 'independent_sources'
    root.mkdir()
    (root / '0.html').write_text('full source')
    return {'mode': 'independent-public-retrieval', 'retrieval_calls': 1, 'deadline_seconds': deadline_seconds,
            'records': [{'url': 'https://public.example/0', 'independently_retrieved': True, 'file': 'independent_sources/0.html'}]}
"""


class CollectBoundary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reader = self.root / "reader.py"
        self.reader.write_text(STUB_READER)
        self.case, self.output = self.root / "case", self.root / "output"
        self.case.mkdir()
        self.output.mkdir()

    def run_worker(self, mode, timeout_seconds=60):
        (self.case / "input.md").write_text(mode)
        evidence = self.root / ("evidence-" + mode)
        evidence.mkdir()
        result = boundary.collect(self.reader, self.case, self.output, evidence, ["https://public.example/0"],
                                  timeout_seconds=timeout_seconds)
        self.assertEqual(list(self.root.glob(".source-collect-*")), [])
        return result, evidence

    def test_complete_result_is_published(self):
        result, evidence = self.run_worker("normal")
        self.assertEqual((evidence / result["records"][0]["file"]).read_text(), "full source")
        self.assertLess(result["deadline_seconds"], 60)

    def test_failed_or_timed_out_worker_publishes_nothing(self):
        for mode, timeout in (("fail", 60), ("slow", 1)):
            with self.subTest(mode):
                result, evidence = self.run_worker(mode, timeout)
                self.assertTrue(result["collection_incomplete"])
                self.assertIsNone(result["retrieval_calls"])
                self.assertEqual(result["collection_worker"]["timed_out"], mode == "slow")
                self.assertFalse(result["records"][0]["independently_retrieved"])
                self.assertFalse((evidence / "independent_sources").exists())


if __name__ == "__main__":
    unittest.main()
