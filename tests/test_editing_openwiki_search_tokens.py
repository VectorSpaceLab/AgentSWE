"""OpenWiki's stale-term search probe matches whole tokens on the pages the change touched.

The case requires the product to keep an unrelated page that says "numeric internal identifiers" and to index
the whole active corpus, while a probe for the removed claim "numeric ID" must find nothing. The deterministic
search assertion used to match query tokens as substrings of every indexed record, so "id" matched
"identifiers" and the preserved page failed the probe. It now matches whole normalized tokens (heading objects
contribute their string values, not their key names) and skips the pages the case declares unaffected; a record
of a changed page that still carries the removed text fails as before (stdlib unittest, no product run).
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TREE = ROOT / "tasks" / "editing" / "openwiki-change-impact" / "tree"


def load(relative: str, name: str):
    """Import one tree module with the tree root on sys.path, then forget the tree's packages again."""
    path = TREE / relative
    before_path, before_modules = list(sys.path), set(sys.modules)
    sys.path[:0] = [str(path.parent), str(TREE)]
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = before_path
        for key in set(sys.modules) - before_modules - {name}:
            sys.modules.pop(key, None)
    return module


REFERENCE = load("evaluator/tests/reference_control.py", "k_openwiki_reference_control")
SA = REFERENCE.sa
BILLING = "openwiki/billing/invoice.md"
USER = "openwiki/model/user.md"
LOGIN = "openwiki/workflows/login.md"


class StaleProbeTokens(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.spec = REFERENCE.load_manifest("test_002")
        self.initial, self.observed = REFERENCE.build_reference_workspace("test_002", self.spec, Path(tmp.name))
        search = self.spec["search"]
        generation = (self.observed / search["root"] / "indexes" / search["index_id"] / "generations"
                      / str(search["generation"]))
        self.index_path = generation / "index.json"

    def records(self, **texts):
        """Give each named record the product-style shape (object headings) and the given text."""
        data = json.loads(self.index_path.read_text(encoding="utf-8"))
        for record in data["documents"]:
            title = Path(record["path"]).stem.title()
            record["headings"] = [{"text": title, "anchor": title.lower(), "offset": 0}]
            if record["path"] in texts:
                record["text"] = texts[record["path"]]
        self.index_path.write_text(json.dumps(data), encoding="utf-8")

    def stale_probe(self, module=None):
        result = (module or SA).evaluate("test_002", self.spec, self.initial, self.observed)
        item = next(a for a in result["assertions"] if a["id"] == "search_stale_terms_removed")
        return item["passed"], item["detail"]

    def test_manifest_keeps_the_probe_and_the_preserved_page(self):
        probe = [q for q in self.spec["search_queries"] if not q["expected_paths"]]
        self.assertEqual([q["query"] for q in probe], ["numeric ID"])
        self.assertIn(BILLING, self.spec["unaffected_pages"])
        fixture = TREE / "test_cases" / "test_002" / "assets" / "project" / "before" / BILLING
        self.assertIn("numeric internal identifiers", fixture.read_text(encoding="utf-8"))

    def test_preserved_page_with_identifiers_passes(self):
        self.records(**{BILLING: "Invoice\nInvoices use numeric internal identifiers.",
                        USER: "User model\nUsers have a string ID such as id: \"usr-7\"."})
        passed, detail = self.stale_probe()
        self.assertTrue(passed, detail)

    def test_changed_page_with_identifiers_is_not_the_removed_claim(self):
        self.records(**{USER: "User model\nIdentifiers are no longer numeric; they are strings such as usr-7."})
        self.assertTrue(self.stale_probe()[0])

    def test_removed_claim_still_indexed_fails(self):
        self.records(**{USER: "User model\nUsers have a numeric ID such as id: 7."})
        passed, detail = self.stale_probe()
        self.assertFalse(passed)
        self.assertIn(USER, detail)

    def test_transitive_stale_claim_on_a_changed_page_fails(self):
        self.records(**{LOGIN: "Login workflow\nLogin sessions contain the numeric user ID."})
        passed, detail = self.stale_probe()
        self.assertFalse(passed)
        self.assertIn(LOGIN, detail)

    def test_heading_key_names_are_not_record_text(self):
        self.assertEqual(SA._record_tokens({"title": "T", "headings": [{"text": "Invoice", "anchor": "invoice",
                                                                        "offset": 3}], "text": "x"}),
                         {"t", "invoice", "x"})


if __name__ == "__main__":
    unittest.main()
