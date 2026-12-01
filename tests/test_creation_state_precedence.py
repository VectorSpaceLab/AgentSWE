"""Creation judge state: the judge's valid structured evaluation_state outranks its prose.

    python3 -m unittest tests/test_creation_state_precedence.py   (standard library only; no model calls)

Every Creation eval's `normalize_evaluation_state` classifies a judged case in this order:

1. The transport (any transport error) and the harness (`evaluation_state: infrastructure_error`) decide first.
2. The judge's structured `evaluation_state`, when it is `scoreable`, `fatal_zero` or `infrastructure_error`,
   decides next. The PPTX and PDF evals keep their guard on that state: a judge `fatal_zero` the harness did not
   gate (harness scoreable, no fatal gate; for PDF also no `semantic_fatal_confirmed`) is not a score.
3. Only a missing or unknown state falls back to the prose: a standalone INFRASTRUCTURE_ERROR or
   INFRASTRUCTURE_INVALID token in `assessment` / `major_errors` (tests/test_creation_judge_markers.py), and then
   the harness state.

The previous order read the prose before the structured state, so a judge that scored a case and said so in
`evaluation_state` lost the case to an infrastructure error whenever its prose quoted a marker token, for example
from a candidate log or the harness evidence it was asked to read.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CREATION = ROOT / "tasks" / "creation"
TASKS = sorted(p.name for p in CREATION.iterdir()
               if (p / "adapter" / "eval-template" / "solution" / "run_eval.py").is_file())
GUARDED = {"document-to-editable-pptx", "scientific-pdf-translation"}
STATES = ("scoreable", "fatal_zero", "infrastructure_error")
HARNESS = {"evaluation_state": "scoreable", "fatal_gate": False, "fatal_reasons": [], "validity_gate": True}
GATED = {"evaluation_state": "fatal_zero", "fatal_gate": True, "fatal_reasons": ["gate"], "validity_gate": True}


def run_eval_path(task: str) -> Path:
    return CREATION / task / "adapter" / "eval-template" / "solution" / "run_eval.py"


def load_normalizer(task: str):
    """Load one task's run_eval.py without leaking its sys.path entry or sibling imports into other tests."""
    saved_path, saved_modules, saved_flag = list(sys.path), set(sys.modules), sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(f"state_precedence_{task.replace('-', '_')}", run_eval_path(task))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_flag
        for name in set(sys.modules) - saved_modules:
            sys.modules.pop(name, None)
    return module.normalize_evaluation_state


NORMALIZERS = {task: load_normalizer(task) for task in TASKS}


def judge(state, assessment="Artifacts are valid; ordinary rubric deductions apply.", major_errors=(), **fields):
    value = {"evaluation_state": state, "score": 40, "dimensions": {}, "assessment": assessment,
             "major_errors": list(major_errors)}
    value.update(fields)
    return value


MARKER_PROSE = [
    {"assessment": "The candidate's own log prints INFRASTRUCTURE_ERROR for a retried fetch; the artifacts are valid."},
    {"major_errors": ["Run report quotes `INFRASTRUCTURE_INVALID` from a dependency but claims success anyway."]},
    {"assessment": "No INFRASTRUCTURE_ERROR or INFRASTRUCTURE_INVALID condition applies; scored under the rubric."},
]


class StructuredStatePrecedence(unittest.TestCase):
    def test_all_adapters_load(self):
        self.assertEqual(len(NORMALIZERS), 10)

    def test_valid_scoreable_state_outranks_prose_marker(self):
        for task, normalize in NORMALIZERS.items():
            for prose in MARKER_PROSE:
                with self.subTest(task=task, prose=prose):
                    self.assertEqual(normalize(judge("scoreable", **prose), dict(HARNESS), []), "scoreable")

    def test_valid_fatal_zero_state_outranks_prose_marker(self):
        for task, normalize in NORMALIZERS.items():
            for prose in MARKER_PROSE:
                with self.subTest(task=task, prose=prose):
                    self.assertEqual(normalize(judge("fatal_zero", score=0, **prose), dict(GATED), []), "fatal_zero")

    def test_structured_infrastructure_state_is_kept(self):
        for task, normalize in NORMALIZERS.items():
            with self.subTest(task=task):
                self.assertEqual(normalize(judge("infrastructure_error"), dict(HARNESS), []), "infrastructure_error")

    def test_transport_and_harness_still_come_first(self):
        for task, normalize in NORMALIZERS.items():
            for state in STATES:
                with self.subTest(task=task, state=state):
                    self.assertEqual(normalize(judge(state), dict(HARNESS), ["HTTP 503 after 5 attempts"]),
                                     "infrastructure_error")
                    self.assertEqual(normalize(judge(state), dict(HARNESS, evaluation_state="infrastructure_error"),
                                               []), "infrastructure_error")

    def test_missing_or_unknown_state_uses_prose_then_harness(self):
        for task, normalize in NORMALIZERS.items():
            for state in (None, "", "valid", "Scoreable"):
                with self.subTest(task=task, state=state):
                    self.assertEqual(normalize(judge(state, **MARKER_PROSE[0]), dict(HARNESS), []),
                                     "infrastructure_error")
                    self.assertEqual(normalize(judge(state), dict(HARNESS), []), "scoreable")
                    self.assertEqual(normalize(judge(state, score=0), dict(GATED), []), "fatal_zero")

    def test_ungated_fatal_zero_guard_is_kept(self):
        for task, normalize in NORMALIZERS.items():
            with self.subTest(task=task):
                state = normalize(judge("fatal_zero", score=0), dict(HARNESS), [])
                self.assertEqual(state, "infrastructure_error" if task in GUARDED else "fatal_zero")
        pdf = NORMALIZERS["scientific-pdf-translation"]
        self.assertEqual(pdf(judge("fatal_zero", score=0, semantic_fatal_confirmed=True), dict(HARNESS), []),
                         "fatal_zero")


class SharedClassifierText(unittest.TestCase):
    """The classifier is one rule: every copy is the same text apart from the PPTX/PDF guard on the judge state."""

    @staticmethod
    def function_text(task: str) -> tuple[str, list[str]]:
        text = run_eval_path(task).read_text(encoding="utf-8")
        tree = ast.parse(text)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "normalize_evaluation_state")
        lines = text.splitlines(True)
        guards = [n for n in fn.body if isinstance(n, ast.If) and "state == 'fatal_zero'" in ast.unparse(n.test)]
        removed = set()
        for guard in guards:
            removed.update(range(guard.lineno - 1, guard.end_lineno))
        kept = "".join(line for index, line in enumerate(lines[fn.lineno - 1:fn.end_lineno], fn.lineno - 1)
                       if index not in removed)
        return kept, [ast.unparse(g) for g in guards]

    def test_copies_match_apart_from_the_guard(self):
        texts = {task: self.function_text(task) for task in TASKS}
        reference = texts["web-research-report"][0]
        for task, (text, guards) in texts.items():
            with self.subTest(task=task):
                self.assertEqual(text, reference)
                self.assertEqual(len(guards), 1 if task in GUARDED else 0)

    def test_structured_state_is_read_before_the_prose(self):
        for task in TASKS:
            with self.subTest(task=task):
                text, _ = self.function_text(task)
                self.assertLess(text.index('if transport_errors or harness.get("evaluation_state")'),
                                text.index('state = model_result.get("evaluation_state")'))
                self.assertLess(text.index('if state in {"scoreable", "fatal_zero", "infrastructure_error"}'),
                                text.index("INFRASTRUCTURE_MARKER.search"))


if __name__ == "__main__":
    unittest.main()
