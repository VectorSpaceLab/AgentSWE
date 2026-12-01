"""Creation document QA: a link to review.html itself is not an external dependency (stdlib unittest).

input/02_interface_and_delivery.md asks for a self-contained offline review.html whose URL fragment identifies the
active claim and evidence. validate_source_native_review.py reported every href that did not start with '#' as a
non-self-contained element dependency, a hard-feature error, so navigation links such as
<a href="review.html#claim=c1&evidence=e1"> to the page itself failed. An <a>/<area> href of exactly review.html or
./review.html, optionally with a fragment, is now accepted; any other file, a query, a remote URL and other elements
that load a resource are still reported."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALUATOR = ROOT / "tasks" / "creation" / "evidence-grounded-document-qa" / "benchmark" / "evaluator"
CASE = EVALUATOR.parent / "dev_cases" / "dev_001"
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
DEPENDENCY = "non-self-contained element dependencies"


def review_result(insert: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "output"
        subprocess.run([sys.executable, str(EVALUATOR / "tests" / "make_contract_fixture.py"), str(CASE), str(output)],
                       check=True, env=ENV)
        review = output / "review.html"
        review.write_text(review.read_text(encoding="utf-8").replace("<body>", "<body>" + insert, 1), encoding="utf-8")
        return subprocess.run([sys.executable, str(EVALUATOR / "validate_source_native_review.py"), str(CASE), str(output)],
                              text=True, capture_output=True, env=ENV)


class SelfLink(unittest.TestCase):
    def test_links_to_the_page_itself_pass(self):
        for href in ("review.html#claim=c1&evidence=e1", "./review.html#claim=c1", "review.html"):
            with self.subTest(href):
                result = review_result(f'<a href="{href}">c1</a><map name="m"><area href="{href}"></map>')
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_other_references_are_still_dependencies(self):
        for insert in ('<a href="other.html#claim=c1">x</a>', '<a href="review.html?claim=c1">x</a>',
                       '<a href="assets/review.html">x</a>', '<iframe src="review.html"></iframe>',
                       '<img src="review.html">', '<link rel="stylesheet" href="review.html">'):
            with self.subTest(insert):
                result = review_result(insert)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(DEPENDENCY, result.stdout)


if __name__ == "__main__":
    unittest.main()
