"""Creation document QA: review targets are checked on the live page the review's scripts build (stdlib unittest; the
browser cases need Node 22+ and a Chromium-family browser and are skipped without them).

input/02_interface_and_delivery.md asks the claim, evidence and source-target elements of review.html to use the
manifest's dom_id/source_dom_id values and to carry data-source-id, data-source-sha256 and data-native-locator; it
does not ask for them to be written in the raw HTML. validate_source_native_review.py checked these elements and
duplicate IDs on the raw HTML text, so a viewer that builds its DOM with JavaScript failed as a hard-feature error and
never reached the browser check. Those checks now run only in validate_viewer_interaction.mjs on the live page after
the review's JavaScript has run: target presence, visibility and data-source-* attributes were already checked there,
and duplicate DOM IDs are now checked there after load and after the last selection. The validator also waits at most
5 s for Chromium to answer Browser.close, so a finished check exits 0 or 1 instead of 13 on an unsettled await."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALUATOR = ROOT / "tasks" / "creation" / "evidence-grounded-document-qa" / "benchmark" / "evaluator"
CASE = EVALUATOR.parent / "dev_cases" / "dev_001"
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
TARGETS = (r'<button id="claim-fixture-claim".*?</button>', r'<button id="evidence-fixture-evidence".*?</button>',
           r'<section id="source-fixture-evidence".*?</section>')


def chromium() -> str | None:
    found = [os.environ.get(k) for k in ("CHROMIUM", "CHROME")]
    found += [shutil.which(n) for n in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")]
    found += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    return next((p for p in found if p and Path(p).is_file()), None)


def node_ok() -> bool:
    node = shutil.which("node")
    if not node:
        return False
    version = subprocess.run([node, "--version"], text=True, capture_output=True).stdout.strip().lstrip("v")
    return version.split(".")[0].isdigit() and int(version.split(".")[0]) >= 22


def scripted_review(output: Path, extra_script: str = "") -> None:
    """Move the fixture's claim, evidence and source-target elements out of the HTML into a script that adds them."""
    path = output / "review.html"
    review = path.read_text(encoding="utf-8")
    markup = []
    for pattern in TARGETS:
        match = re.search(pattern, review, re.S)
        markup.append(match.group(0))
        review = review.replace(match.group(0), "", 1)
    builder = ("<script>document.body.insertAdjacentHTML('afterbegin'," + json.dumps("".join(markup)).replace("</", "<\\/")
               + ");" + extra_script + "</script>")
    review = review.replace('<script type="application/json"', builder + '<script type="application/json"', 1)
    for pattern in TARGETS:
        assert not re.search(pattern, review, re.S)
    path.write_text(review, encoding="utf-8")


class LiveDom(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / "output"
        subprocess.run([sys.executable, str(EVALUATOR / "tests" / "make_contract_fixture.py"), str(CASE), str(self.output)],
                       check=True, env=ENV)

    def static(self) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(EVALUATOR / "validate_source_native_review.py"), str(CASE), str(self.output)],
                              text=True, capture_output=True, env=ENV)

    def browser(self) -> list[str]:
        browser = chromium()
        if browser is None or not node_ok():
            self.skipTest("needs Node 22+ and a Chromium-family browser")
        result = subprocess.run(["node", str(EVALUATOR / "validate_viewer_interaction.mjs"), str(self.output / "review.html"),
                                 str(self.output / "review_manifest.json")], text=True, capture_output=True,
                                env={**ENV, "CHROMIUM": browser}, timeout=180)
        value = json.loads(result.stdout)
        if value.get("skipped"):
            self.skipTest("browser unavailable: " + str(value.get("reason")))
        # The harness reads any other exit code as a browser infrastructure failure (no score).
        self.assertIn(result.returncode, (0, 1), result.stderr[-500:])
        return value["errors"]

    def test_script_built_targets_pass_the_static_check(self):
        scripted_review(self.output)
        result = self.static()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_script_built_targets_are_found_on_the_live_page(self):
        scripted_review(self.output)
        errors = self.browser()
        for fragment in ("lacks a visible meaningful reciprocal target", "does not expose exact bundled bytes",
                         "duplicate DOM IDs", "interaction failed"):
            self.assertFalse([e for e in errors if fragment in e], errors)

    def test_live_duplicate_ids_are_reported(self):
        scripted_review(self.output, "document.body.insertAdjacentHTML('beforeend','<i id=\"twin\"></i>'+'<i id=\"twin\"></i>');")
        self.assertEqual(self.static().returncode, 0)
        self.assertIn("review.html has duplicate DOM IDs: twin", self.browser())

    def test_duplicates_created_by_a_selection_are_reported(self):
        scripted_review(self.output)
        review = self.output / "review.html"
        wrap = ("<script>const pick=window.__reviewTestApi.selectEvidence;window.__reviewTestApi.selectEvidence=id=>{"
                "document.body.insertAdjacentHTML('beforeend','<i id=\"late\"></i>'+'<i id=\"late\"></i>');return pick(id);};"
                "</script></body>")
        review.write_text(review.read_text(encoding="utf-8").replace("</body>", wrap, 1), encoding="utf-8")
        self.assertIn("review.html has duplicate DOM IDs: late", self.browser())

    def test_live_source_attributes_are_checked(self):
        scripted_review(self.output, "document.getElementById('source-fixture-evidence').setAttribute('data-source-id','other.html');")
        self.assertEqual(self.static().returncode, 0)
        errors = self.browser()
        self.assertTrue([e for e in errors if "source target does not expose exact bundled bytes" in e], errors)


if __name__ == "__main__":
    unittest.main()
