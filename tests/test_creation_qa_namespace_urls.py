"""Creation document QA: standard SVG namespace identifiers are not reported as literal remote URLs (stdlib unittest).

input/02_interface_and_delivery.md asks review.html to render source SVGs and to have no remote URL or network
dependency. A namespace identifier names a vocabulary and is never fetched, yet validate_source_native_review.py
reported `xmlns="http://www.w3.org/2000/svg"` (and the XLink identifier) as "a literal remote or file URL", a
hard-feature error, wherever SVG was written: on inline <svg> tags, in SVG serialized or built by scripts, and in
escaped SVG source shown as text. Exactly these two identifiers are now left out of the literal URL scan; every
other http(s)/ws(s)/file URL, including other w3.org URLs and longer URLs that start with an identifier, is still
reported, and the CSS url()/@import scan is unchanged."""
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
LITERAL = "review.html contains a literal remote or file URL"

NAMESPACE_FORMS = {
    "inline svg": '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"><rect/></svg>',
    "prefixed declaration": "<svg xmlns:ns0='http://www.w3.org/2000/svg'></svg>",
    "serialized in script": '<script>const a="<svg xmlns=\\"http://www.w3.org/2000/svg\\"></svg>";'
                            "const b=`<svg xmlns='http://www.w3.org/2000/svg'>`;</script>",
    "unicode-escaped quote": '<script>const c="<svg xmlns=\\u0022http://www.w3.org/2000/svg\\u0022>";</script>',
    "createElementNS": "<script>const NS='http://www.w3.org/2000/svg';"
                       'document.createElementNS("http://www.w3.org/2000/svg","g");</script>',
    "escaped source text": "<pre>&lt;svg xmlns=&quot;http://www.w3.org/2000/svg&quot; "
                           "xmlns:xlink=&#34;http://www.w3.org/1999/xlink&#34;&gt;</pre>",
}
REMOTE_URLS = {
    "remote script text": "<script>const u='https://example.org/data.json';</script>",
    "longer w3.org url": "<script>const u='http://www.w3.org/2000/svg/extra.js';</script>",
    "query after identifier": "<script>const u='http://www.w3.org/2000/svg?x=1';</script>",
    "https namespace lookalike": '<svg xmlns="https://www.w3.org/2000/svg"></svg>',
    "other w3.org namespace": '<div xmlns="http://www.w3.org/1999/xhtml"></div>',
    "file url": "<pre>file:///etc/hosts</pre>",
    "websocket": "<script>const s='wss://example.org/socket';</script>",
    "remote url beside a namespace": '<svg xmlns="http://www.w3.org/2000/svg"><text>see https://example.org</text></svg>',
}


def review_result(insert: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "output"
        subprocess.run([sys.executable, str(EVALUATOR / "tests" / "make_contract_fixture.py"), str(CASE), str(output)],
                       check=True, env=ENV)
        review = output / "review.html"
        review.write_text(review.read_text(encoding="utf-8").replace("<body>", "<body>" + insert, 1), encoding="utf-8")
        return subprocess.run([sys.executable, str(EVALUATOR / "validate_source_native_review.py"), str(CASE), str(output)],
                              text=True, capture_output=True, env=ENV)


class NamespaceUrls(unittest.TestCase):
    def test_namespace_identifiers_are_not_remote_urls(self):
        for name, insert in NAMESPACE_FORMS.items():
            with self.subTest(name):
                result = review_result(insert)
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_other_urls_are_still_reported(self):
        for name, insert in REMOTE_URLS.items():
            with self.subTest(name):
                result = review_result(insert)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(LITERAL, result.stdout)

    def test_css_and_attribute_dependencies_are_unchanged(self):
        result = review_result('<svg xmlns="http://www.w3.org/2000/svg"><image href="http://www.w3.org/2000/svg"/></svg>'
                               '<div style="background:url(bg.png)">x</div>')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("non-self-contained element dependencies", result.stdout)
        self.assertIn("non-self-contained CSS reference", result.stdout)
        self.assertNotIn(LITERAL, result.stdout)


if __name__ == "__main__":
    unittest.main()
