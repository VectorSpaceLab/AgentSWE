"""Schema-guided web extraction: trace locators may name the operated control or an exact source row.

input/02_interface_and_delivery.md says a trace locator must identify the actual affected relative source path,
control, image region, record identity, patch sequence, or prohibited target. The validator compared locators only
with its private canonical targets: a descriptive control name (`control:include-retained-inspection-lots`, matched
word by word), the data page a click loads (`assets/site/pages/lots-2.json`) or `<record>#sequence=<n>`. A trace that
named the control it actually clicked (`assets/site/index.html #next`, `[id="mode"]`, the CSS path) or the exact row
it applied (`journal.ndjson#line=2`, `ledger.json#/3`) lost every required state action or update and was capped as a
hard-feature failure.

locator_reference_adapter.py now resolves those references against the active, immutable case assets in a private
comparison view: the control must exist in the active entry page and be the one the case's workflow operates for that
step, and the event must carry the step's action, state and a screenshot; a row reference must address one existing
row or object. A bare page path, another control, a missing screenshot or a wrong row is still rejected, and the
submitted trace is not changed. The interface text states the accepted control form for `set_mode`/`load_more` in both
the benchmark and the Builder copy of input/02_interface_and_delivery.md; the tests check that the two copies agree and
that every form the text allows binds.

    python3 -m unittest tests/test_creation_schema_locator_references.py   (standard library; no browser, no bytecode)

The validator runs in-process on evaluator-built reference bundles with the trusted browser replay stubbed out.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BENCHMARK = ROOT / "tasks" / "creation" / "schema-guided-web-extraction" / "benchmark"
EVALUATOR = BENCHMARK / "evaluator"
SIBLINGS = ("case_truth", "trusted_evidence", "workflow_browser", "locator_reference_adapter", "make_reference_bundle")


@contextlib.contextmanager
def evaluator_modules():
    """Import the evaluator's sibling modules from its directory; leave sys.path and sys.modules as they were."""
    saved_path, saved_modules, saved_flag = list(sys.path), dict(sys.modules), sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    for name in SIBLINGS:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(EVALUATOR))
    try:
        import workflow_browser
        workflow_browser.verify = lambda *args, **kwargs: {"valid": True, "evaluation_state": "scoreable", "snapshots": []}
        yield
    finally:
        sys.path[:] = saved_path
        for name in set(sys.modules) - set(saved_modules):
            sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        sys.dont_write_bytecode = saved_flag


def case_dir(case_id: str) -> Path:
    return BENCHMARK / ("dev_cases" if case_id.startswith("dev_") else "test_cases") / case_id


class LocatorReferences(unittest.TestCase):
    CASES = ("test_001", "test_003", "test_005")

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="schema-locators-")
        cls.root = Path(cls.tmp.name)
        with evaluator_modules():
            import make_reference_bundle
            for case_id in cls.CASES:
                make_reference_bundle.build(case_dir(case_id), cls.root / "reference" / case_id)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def validate(self, case_id: str, name: str, mutate) -> tuple[dict, list]:
        output = self.root / name
        shutil.copytree(self.root / "reference" / case_id, output)
        path = output / "interaction_trace.json"
        trace = json.loads(path.read_text(encoding="utf-8"))
        mutate(trace)
        path.write_text(json.dumps(trace, indent=2) + "\n", encoding="utf-8")
        submitted = path.read_bytes()
        result_path = self.root / f"{name}.json"
        with evaluator_modules():
            spec = importlib.util.spec_from_file_location("schema_validate_case_under_test", EVALUATOR / "validate_case.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            argv = ["validate_case.py", "--case-dir", str(case_dir(case_id)), "--output-dir", str(output),
                    "--result", str(result_path)]
            with mock.patch.object(sys, "argv", argv):
                module.main()
        self.assertEqual(path.read_bytes(), submitted, "the submitted trace must not change")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        return result, [e for e in result["errors"] if e.startswith(("required_state_action_missing", "required_action"))]

    @staticmethod
    def set_locators(action: str, locator: str, drop_screenshot: bool = False):
        def mutate(trace):
            for event in trace:
                if event["action"] == action:
                    event["locator"] = locator
                    if drop_screenshot:
                        event.pop("screenshot", None)
        return mutate

    def test_reference_bundle_is_valid(self):
        result, missing = self.validate("test_001", "reference-test_001", lambda trace: None)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["locator_reference_bindings"], [])

    def test_operated_control_references_are_accepted(self):
        page = "assets/site/index.html"
        css_next = "html:nth-of-type(1) > body:nth-of-type(1) > button:nth-of-type(2)"
        for name, mode, more in (
                ("space-id", f"{page} #mode", f"{page} #next"),
                ("separator-attribute", f'{page}::[id="mode"]', f"{page} :: [id='next']"),
                ("tag-id-site-relative", "index.html button#mode", "index.html button#next"),
                ("css-path", f"{page}#html:nth-of-type(1) > body:nth-of-type(1) > button:nth-of-type(1)", f"{page} {css_next}")):
            with self.subTest(form=name):
                def mutate(trace, mode=mode, more=more):
                    self.set_locators("set_mode", mode)(trace)
                    self.set_locators("load_more", more)(trace)
                result, missing = self.validate("test_001", f"control-{name}", mutate)
                self.assertEqual(result["errors"], [])
                self.assertEqual(len(result["locator_reference_bindings"]), 5)  # one set_mode, four load_more

    def test_unidentified_or_wrong_controls_are_rejected(self):
        page = "assets/site/index.html"
        cases = (
            ("bare-page", self.set_locators("load_more", page)),
            ("selector-without-page", self.set_locators("load_more", "#next")),
            ("other-control", self.set_locators("load_more", f"{page} #mode")),
            ("control-of-another-step", self.set_locators("set_mode", f"{page} #next")),
            ("unknown-control", self.set_locators("load_more", f"{page} #load-more")),
            ("no-screenshot", self.set_locators("load_more", f"{page} #next", drop_screenshot=True)),
        )
        for name, mutate in cases:
            with self.subTest(case=name):
                result, missing = self.validate("test_001", f"reject-{name}", mutate)
                self.assertTrue(missing, result["errors"])
                self.assertFalse(result["hard_feature_valid"])

    def test_states_cannot_be_relabelled(self):
        def mutate(trace):
            self.set_locators("load_more", "assets/site/index.html #next")(trace)
            pages = [event for event in trace if event["action"] == "load_more"]
            pages[0]["state"], pages[1]["state"] = pages[1]["state"], pages[0]["state"]
        result, missing = self.validate("test_001", "relabelled", mutate)
        self.assertIn("required_state_missing_or_out_of_order:mode:all/page:3", result["errors"])
        self.assertFalse(result["hard_feature_valid"])

    def test_public_text_states_the_control_locator_rule(self):
        task = BENCHMARK.parent
        copies = [task / "benchmark" / "input" / "02_interface_and_delivery.md",
                  task / "builder_package" / "input" / "02_interface_and_delivery.md"]
        rules = []
        for path in copies:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                     if line.startswith("  - For an action that operates a control in a page")]
            self.assertEqual(len(lines), 1, path)
            rules.append(lines[0])
        self.assertEqual(rules[0], rules[1], "the Builder copy and the benchmark copy must state the same rule")
        for form in ("`<id>`", "`#<id>`", "`<tag>#<id>`", '`[id="<id>"]`', '`<tag>[id="<id>"]`', "`::`", "`#`",
                     "`assets/site/<page>.html::#<id>`", "A page path alone, or a selector without its page"):
            self.assertIn(form, rules[0])

    def test_every_documented_control_form_is_accepted(self):
        """Each combination the interface text allows binds; a bare page or a selector without its page does not."""
        case = case_dir("test_001")
        with evaluator_modules():
            from case_truth import build_truth
            from locator_reference_adapter import normalize_events
            oracles = json.loads((EVALUATOR / "oracles.json").read_text(encoding="utf-8"))["cases"]
            steps = build_truth(case, oracles["test_001"])["state_steps"]
            step = next(s for s in steps if s["action"] == "load_more")

            def binds(locator: str) -> bool:
                event = {"action": "load_more", "state": step["state"], "screenshot": "screenshots/x.png", "locator": locator}
                return bool(normalize_events(case, [event], steps, ("next", "mode"))[1])

            accepted = []
            for page in ("assets/site/index.html", "index.html"):
                for separator in (" ", "::", " :: ", "#"):
                    for selector in ("next", "#next", "button#next", '[id="next"]', 'button[id="next"]'):
                        accepted.append(page + separator + selector)
            accepted.append("assets/site/<page>.html::#<id>".replace("<page>", "index").replace("<id>", "next"))
            for locator in accepted:
                with self.subTest(locator=locator):
                    self.assertTrue(binds(locator))
            for locator in ("assets/site/index.html", "index.html", "#next", 'button[id="next"]', "next",
                            "assets/site/index.html#control=#next", "assets/site/index.html #mode",
                            "assets/site/index.html BUTTON#next", "assets/site/other.html #next"):
                with self.subTest(locator=locator):
                    self.assertFalse(binds(locator))

    def journal_lines(self, mutate_line=lambda n, size: n, suffix=False):
        journal = case_dir("test_005") / "assets" / "recovery" / "fallback" / "journal.ndjson"
        rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]

        def mutate(trace):
            for event in trace:
                if event["action"] == "apply_patch":
                    record, sequence = event["locator"].split("#sequence=")
                    n = next(i for i, row in enumerate(rows, 1)
                             if row["package_id"] == record and row["sequence"] == int(sequence))
                    event["locator"] = (f"assets/recovery/fallback/journal.ndjson#line={mutate_line(n, len(rows))}"
                                        + (f"&sequence={sequence}" if suffix else ""))
        return mutate

    def test_exact_source_rows_are_accepted(self):
        for name, mutate in (("line", self.journal_lines()), ("line-sequence", self.journal_lines(suffix=True))):
            with self.subTest(form=name):
                result, missing = self.validate("test_005", f"row-{name}", mutate)
                self.assertEqual(result["errors"], [])
                self.assertEqual(len(result["locator_reference_bindings"]), 3)

        ledger = json.loads((case_dir("test_003") / "assets" / "site" / "amendments" / "ledger.json").read_text())

        def pointer(trace):
            for event in trace:
                if event["action"] == "apply_update":
                    record, sequence = event["locator"].split("#sequence=")
                    k = next(i for i, row in enumerate(ledger) if row["filing"] == record and row["sequence"] == int(sequence))
                    event["locator"] = f"assets/site/amendments/ledger.json#/{k}"
        result, missing = self.validate("test_003", "row-pointer", pointer)
        self.assertEqual(result["errors"], [])

    def test_wrong_rows_are_rejected(self):
        result, _ = self.validate("test_005", "row-wrong", self.journal_lines(lambda n, size: n % size + 1))
        self.assertIn("required_action_order:apply_patch", result["errors"])
        self.assertTrue(any(e.startswith("field_evidence_unsupported:") for e in result["errors"]), result["errors"])
        result, missing = self.validate("test_005", "row-out-of-range", self.journal_lines(lambda n, size: size + n))
        self.assertTrue(any(e.startswith("required_action_target_missing:apply_patch:") for e in missing), missing)
        result, missing = self.validate("test_005", "row-wrong-sequence", self.journal_lines(suffix=True, mutate_line=lambda n, size: n % size + 1))
        self.assertTrue(any(e.startswith("required_action_target_missing:apply_patch:") for e in missing), missing)


if __name__ == "__main__":
    unittest.main()
