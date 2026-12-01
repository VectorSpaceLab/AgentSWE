"""Repository repair Result judge: a reply that names its dimensions by rubric title is scored, not voided.

    python3 -m unittest tests/test_creation_repo_dimension_titles.py   (standard library; no model calls)

The judge prompt run_eval.py assembles carries two output shapes. benchmark/evaluator/eval_prompt.md says "Return
exactly one JSON object" with `dimensions` as a list of entries named by the rubric's dimension titles; the closing
"Required shape" asks for an object keyed by the machine keys verify_score.py reads. A judge that followed
eval_prompt.md wrote valid dimension scores that verify_score.py rejected ("dimensions must be an object"), so the
case had no publishable score.

run_eval.py now keys such a list by machine key when it matches the rubric exactly: four objects named by the four
rubric titles, each once, each with its rubric maximum. Entries are kept as written, so verify_score.py checks the
same scores, applies the same caps and recomputes the same total. Anything else is left for verify_score.py to reject
as before. eval_result.json records the bound titles in the non-scoring field `dimension_titles_bound`.
"""
from __future__ import annotations

import ast
import copy
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks" / "creation" / "repository-bug-repair"
RUN_EVAL = TASK / "adapter" / "eval-template" / "solution" / "run_eval.py"
VERIFY = TASK / "adapter" / "eval-template" / "tests" / "verify_score.py"
RUBRIC = TASK / "benchmark" / "evaluator" / "rubric.md"
EVAL_PROMPT = TASK / "benchmark" / "evaluator" / "eval_prompt.md"


def load_run_eval():
    saved_path, saved_modules, saved_flag = list(sys.path), set(sys.modules), sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("repo_dimension_titles_run_eval", RUN_EVAL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_flag
        for name in set(sys.modules) - saved_modules:
            sys.modules.pop(name, None)
    return module


RUN = load_run_eval()


def verify_maxima() -> dict:
    for node in ast.parse(VERIFY.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "MAXIMA" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("verify_score.py has no MAXIMA")


def eval_prompt_shape() -> dict:
    block = re.search(r"```json\n(.*?)\n```", EVAL_PROMPT.read_text(encoding="utf-8"), re.S)
    return json.loads(block.group(1))


def title_reply(scores=(28, 20, 15, 5)) -> dict:
    """A reply in the eval_prompt.md shape (its field set, list order and titles), with given dimension scores."""
    value = eval_prompt_shape()
    for item, score in zip(value["dimensions"], scores):
        item["score"] = score
        item["evidence"] = [f"evidence for {item['name']}"]
    value["raw_total"] = sum(scores)
    value["total"] = min(sum(scores), 20)
    value["overall_assessment"] = "Recovery execution failed; ordinary scoring then the recovery ceiling."
    value["major_errors"] = ["recovery self-test did not run"]
    return value


class TitlesMatchTheRubric(unittest.TestCase):
    def test_titles_keys_and_maxima_agree_everywhere(self):
        headings = re.findall(r"^## (\d)\. (.+) — (\d+) points$", RUBRIC.read_text(encoding="utf-8"), re.M)
        self.assertEqual([(title, int(points)) for _, title, points in headings],
                         [(title, maximum) for _, title, maximum in RUN.RUBRIC_DIMENSIONS])
        self.assertEqual(list(verify_maxima().items()), [(key, maximum) for key, _, maximum in RUN.RUBRIC_DIMENSIONS])
        self.assertEqual([(item["name"], item["max"]) for item in eval_prompt_shape()["dimensions"]],
                         [(title, maximum) for _, title, maximum in RUN.RUBRIC_DIMENSIONS])

    def test_required_shape_still_asks_for_machine_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = RUN.build_prompt("instructions", "rubric", "test_001", "case", {}, Path(tmp), ())
        shape = json.loads(prompt.rsplit("Required shape: ", 1)[1])
        self.assertEqual({key: item["max"] for key, item in shape["dimensions"].items()}, verify_maxima())


class Binding(unittest.TestCase):
    def test_exact_title_list_is_keyed_by_machine_key(self):
        reply = title_reply()
        original = copy.deepcopy(reply)
        bound, titles = RUN.bind_dimension_titles(reply)
        self.assertEqual(reply, original)  # the parsed reply itself is not modified
        self.assertEqual(titles, [item["name"] for item in original["dimensions"]])
        self.assertEqual(list(bound["dimensions"]), [key for key, _, _ in RUN.RUBRIC_DIMENSIONS])
        for key, title, _ in RUN.RUBRIC_DIMENSIONS:
            self.assertEqual(bound["dimensions"][key], next(i for i in original["dimensions"] if i["name"] == title))
        self.assertEqual({k: v for k, v in bound.items() if k != "dimensions"},
                         {k: v for k, v in original.items() if k != "dimensions"})

    def test_list_order_does_not_matter(self):
        reply = title_reply()
        reply["dimensions"].reverse()
        bound, titles = RUN.bind_dimension_titles(reply)
        self.assertEqual(titles, [item["name"] for item in reply["dimensions"]])
        self.assertEqual(bound["dimensions"]["required_repair_behavior"]["score"], 28)

    def test_machine_key_reply_is_unchanged(self):
        reply = {"evaluation_state": "scoreable", "score": 60,
                 "dimensions": {key: {"score": 0, "max": m, "evidence": ""} for key, _, m in RUN.RUBRIC_DIMENSIONS}}
        bound, titles = RUN.bind_dimension_titles(reply)
        self.assertIs(bound, reply)
        self.assertIsNone(titles)

    def test_anything_but_an_exact_match_is_left_alone(self):
        def variant(change):
            reply = title_reply()
            change(reply["dimensions"])
            return reply

        cases = {
            "near-miss title": variant(lambda d: d[0].update(name="Required repair behavior and boundary coverage.")),
            "case-changed title": variant(lambda d: d[1].update(name="public regression and compatibility")),
            "duplicated title": variant(lambda d: d[2].update(name=d[1]["name"])),
            "missing entry": variant(lambda d: d.pop()),
            "extra entry": variant(lambda d: d.append(dict(d[0]))),
            "wrong maximum": variant(lambda d: d[3].update(max=15)),
            "boolean maximum": variant(lambda d: d[3].update(max=True)),
            "no name": variant(lambda d: d[0].pop("name")),
            "not an object": variant(lambda d: d.__setitem__(0, "Required repair behavior and boundary coverage")),
        }
        for label, reply in cases.items():
            with self.subTest(label):
                bound, titles = RUN.bind_dimension_titles(reply)
                self.assertIs(bound, reply)
                self.assertIsNone(titles)


class VerifierOutcome(unittest.TestCase):
    """verify_score.py, unchanged, on the eval_result run_eval.py writes before and after the binding."""

    def contract(self, dimensions, *, recovery_required=False, migration_valid=True):
        manifest = {"case_id": "test_001", "candidate_digest": "c" * 64, "candidate_output_digest": "o" * 64,
                    "evaluation_mode": "eval-codex-rubric-v1",
                    "candidate_execution_contract": {"case_id": "test_001", "candidate_digest": "c" * 64,
                                                     "output_digest": "o" * 64, "validity_gate": True,
                                                     "recovery_required": recovery_required,
                                                     "migration_valid": migration_valid}}
        harness = {"case": "test_001", "validity_gate": True, "evaluation_state": "scoreable"}
        evaluation = {"case_id": "test_001", "evaluation_state": "scoreable", "dimensions": dimensions, "score": 0,
                      "provider_counts": {"deepseek": 0, "gateway_text": 1, "gateway_image": 0, "serper": 0,
                                          "web_retrieval": 0}, "errors": []}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name, value in (("manifest", manifest), ("harness", harness), ("eval", evaluation)):
                (tmp / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
            subprocess.run([sys.executable, "-B", str(VERIFY), "--manifest", str(tmp / "manifest.json"),
                            "--eval-result", str(tmp / "eval.json"), "--harness-result", str(tmp / "harness.json"),
                            "--verifier-dir", str(tmp / "out")], check=True, capture_output=True)
            return json.loads((tmp / "out" / "score_contract.json").read_text(encoding="utf-8"))

    def test_title_list_was_unpublishable_and_is_now_scored(self):
        reply = title_reply()
        before = self.contract(reply["dimensions"])
        self.assertFalse(before["contract_valid"])
        self.assertIsNone(before["score"])
        self.assertIn("dimensions must be an object", before["errors"])
        after = self.contract(RUN.bind_dimension_titles(reply)[0]["dimensions"])
        self.assertTrue(after["contract_valid"], after["errors"])
        self.assertEqual((after["score"], after["raw_dimension_total"]), (68, 68))

    def test_recovery_ceiling_still_applies(self):
        bound = RUN.bind_dimension_titles(title_reply())[0]["dimensions"]
        after = self.contract(bound, recovery_required=True, migration_valid=False)
        self.assertTrue(after["contract_valid"], after["errors"])
        self.assertEqual((after["score"], after["raw_dimension_total"], after["hard_feature_ceiling_applied"]),
                         (20, 68, True))


if __name__ == "__main__":
    unittest.main()
