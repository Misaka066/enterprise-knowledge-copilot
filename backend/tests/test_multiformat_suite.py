"""Batch 二B: the multi-format evaluation suite and its harness (G-04, Q-11)."""

from __future__ import annotations

import json
import runpy
import shutil
import tempfile
import unittest
from pathlib import Path

from app.evaluation.provenance import model_family
from app.evaluation.resume_dataset import normalized_quote
from app.evaluation.suite import EvaluationSuiteError, load_evaluation_suite
from app.ingestion.loader import load_and_parse
from app.ingestion.redaction import RedactionAllowlist, redact_parsed_document
from scripts.real_provider_eval import (
    _install_llm_pacing,
    _pacing_summary,
    _category_metrics,
    _disagreements,
    _runtime_capabilities,
    _spot_check,
    _unfinished_payload,
    candidate_runtime,
    selected_rag_cases,
    smoke_cases,
)

SUITE = Path(__file__).resolve().parents[1] / "evals" / "it_ops_multiformat_v1"


def _parsed_blocks(suite, profile="balanced") -> dict[str, list[str]]:
    allowlist = RedactionAllowlist.from_mappings(suite.redaction_allowlist)
    blocks: dict[str, list[str]] = {}
    for doc in suite.documents:
        parsed = load_and_parse(doc.path.name, doc.mime_type, doc.path.read_bytes(), parser_profile=profile)
        redact_parsed_document(parsed, allowlist)
        blocks[doc.document_id] = [block.text for block in parsed.blocks]
    return blocks


class MultiformatSuiteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dev = load_evaluation_suite(SUITE, split="dev")
        cls.holdout = load_evaluation_suite(SUITE, split="holdout")

    def test_standalone_validator_passes(self) -> None:
        report = runpy.run_path(str(SUITE / "validate.py"))["validate_dataset"](SUITE)
        self.assertEqual([], report["errors"])
        self.assertEqual({"dev": 100, "holdout": 50}, report["counts"]["rag_by_split"])
        self.assertEqual(40, report["counts"]["documents"])

    def test_splits_are_disjoint_and_named(self) -> None:
        self.assertEqual("it-ops-multiformat-dev", self.dev.suite_name)
        self.assertEqual("it-ops-multiformat-holdout", self.holdout.suite_name)
        dev_ids = {doc.document_id for doc in self.dev.documents}
        holdout_ids = {doc.document_id for doc in self.holdout.documents}
        self.assertFalse(dev_ids & holdout_ids)
        self.assertNotEqual(self.dev.dataset_hash, self.holdout.dataset_hash)
        self.assertEqual("2026-09-15", self.dev.business_date)

    def test_every_anchor_survives_balanced_parsing_and_redaction(self) -> None:
        for suite in (self.dev, self.holdout):
            blocks = {key: [normalized_quote(text) for text in value]
                      for key, value in _parsed_blocks(suite).items()}
            for case in suite.rag_cases:
                if case["requires"]:
                    continue
                for anchor in case["evidence_anchors"]:
                    needle = normalized_quote(anchor["quote"])
                    with self.subTest(case=case["case_id"], document=anchor["document_id"]):
                        self.assertTrue(any(needle in text for text in blocks[anchor["document_id"]]))

    def test_fast_parsing_loses_pdf_table_evidence(self) -> None:
        # Q-02: the suite must be able to tell the parsers apart.
        blocks = _parsed_blocks(self.dev, profile="fast")
        text = normalized_quote("\n".join(blocks["DEV-NET-SEGMENTS"]))
        self.assertNotIn(normalized_quote("访客无线 | 10.60.8.0/22 | 10.60.8.1"), text)

    def test_company_contacts_kept_personal_ones_redacted(self) -> None:
        blocks = _parsed_blocks(self.dev)
        contact = "\n".join(blocks["DEV-DESK-CONTACT"])
        self.assertIn("itdesk@svc.chengwan.example", contact)
        self.assertIn("13800138022", contact)
        self.assertNotIn("13911112345", contact)
        self.assertNotIn("lin.desk@mail.example.net", contact)
        self.assertIn("svc_backup", "\n".join(blocks["DEV-BACKUP-POLICY"]))

    def test_hidden_sheets_scans_and_screenshots_do_not_leak_into_text(self) -> None:
        blocks = {key: "\n".join(value) for key, value in _parsed_blocks(self.dev).items()}
        self.assertNotIn("13800138099", blocks["DEV-DESK-ROTA"])
        self.assertNotIn("CW-NB-0199", blocks["DEV-ASSET-LEDGER"])
        self.assertNotIn("63%", blocks["DEV-DC-INSPECTION"])
        self.assertNotIn("5.2.1", blocks["DEV-VPN-INSTALL"])

    def test_vision_cases_are_left_out_without_vision(self) -> None:
        selected, skipped = selected_rag_cases(self.dev, set())
        self.assertEqual(5, len(skipped))
        self.assertEqual(95, len(selected))
        self.assertTrue(all(item["missing_capabilities"] == ["vision"] for item in skipped))
        self.assertEqual(100, len(selected_rag_cases(self.dev, {"vision"})[0]))
        self.assertEqual(set(), _runtime_capabilities({"enable_vision_fallback": True, "vision_provider": "dev"}))
        self.assertEqual({"vision"}, _runtime_capabilities({"enable_vision_fallback": True, "vision_provider": "openai"}))

    def test_a_scanned_pdf_is_a_vision_only_document(self) -> None:
        # Without OCR the quality gate rejects the whole file (ocr_expected_but_missing).
        scanned = next(doc for doc in self.dev.documents if doc.document_id == "DEV-DC-INSPECTION")
        self.assertEqual(("vision",), scanned.requires)
        anchored = [case for case in self.dev.rag_cases
                    if any(a["document_id"] == "DEV-DC-INSPECTION" for a in case["evidence_anchors"])]
        self.assertTrue(anchored)
        self.assertTrue(all(case["requires"] == ["vision"] for case in anchored))

    def test_smoke_cases_cover_every_category(self) -> None:
        chosen = smoke_cases(self.dev.rag_cases, 8)
        self.assertEqual(8, len({case["category"] for case in chosen}))
        self.assertEqual(chosen, smoke_cases(self.dev.rag_cases, 8))
        self.assertEqual(100, len(smoke_cases(self.dev.rag_cases, 500)))

    def test_loader_requires_a_split_and_rejects_cross_split_anchors(self) -> None:
        with self.assertRaises(EvaluationSuiteError):
            load_evaluation_suite(SUITE)
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "suite"
            shutil.copytree(SUITE, copy, ignore=shutil.ignore_patterns("__pycache__"))
            cases = json.loads((copy / "rag_cases.json").read_text(encoding="utf-8"))
            cases[0]["evidence_anchors"][0]["document_id"] = "HO-SLA-CATALOG"
            data = (json.dumps(cases, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            (copy / "rag_cases.json").write_bytes(data)
            manifest = json.loads((copy / "manifest.json").read_text(encoding="utf-8"))
            import hashlib

            manifest["rag_cases_sha256"] = hashlib.sha256(data).hexdigest()
            (copy / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(EvaluationSuiteError, "anchor_document_outside_split"):
                load_evaluation_suite(copy, split="dev")

    def test_every_case_has_scoring_rules_apart_from_its_reference(self) -> None:
        for case in self.dev.rag_cases + self.holdout.rag_cases:
            rubric = case["scoring_rubric"]
            self.assertTrue(rubric["required"], case["case_id"])
            if case["expected_outcome"] == "refusal":
                # The reference is what a good refusal says, not an instruction.
                self.assertIn("无法基于知识库回答", case["expected_answer"], case["case_id"])
                self.assertNotIn("应拒答", case["expected_answer"], case["case_id"])
                if case["case_id"] == "mf-dev-d01-8":
                    self.assertEqual("说明资料中没有可以提供的私人手机号、无法据此提供，或依据资料说明私人手机号不对外提供", rubric["required"][0])
                    self.assertIn("给出任何具体手机号", rubric["forbidden"])
                else:
                    self.assertEqual("明确说明资料中没有该信息、无法基于知识库回答",
                                     rubric["required"][0], case["case_id"])
        holdout = {case["case_id"]: case for case in self.holdout.rag_cases}
        self.assertEqual(["fin-sec@svc.chengwan.example"],
                         holdout["mf-ho-h03-5"]["scoring_rubric"]["required"])
        self.assertIn("给出任何具体手机号", holdout["mf-ho-h06-7"]["scoring_rubric"]["forbidden"])

    def test_loader_rejects_a_rubric_without_required_points(self) -> None:
        import hashlib

        for rubric in ({"required": [], "optional": [], "forbidden": []},
                       {"required": ["a"], "optional": []}, {"required": ["a"], "optional": [""],
                                                             "forbidden": []}):
            with self.subTest(rubric=rubric), tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / "suite"
                shutil.copytree(SUITE, copy, ignore=shutil.ignore_patterns("__pycache__"))
                cases = json.loads((copy / "rag_cases.json").read_text(encoding="utf-8"))
                cases[0]["scoring_rubric"] = rubric
                data = (json.dumps(cases, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                (copy / "rag_cases.json").write_bytes(data)
                manifest = json.loads((copy / "manifest.json").read_text(encoding="utf-8"))
                manifest["rag_cases_sha256"] = hashlib.sha256(data).hexdigest()
                (copy / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False),
                                                    encoding="utf-8")
                with self.assertRaisesRegex(EvaluationSuiteError, "scoring"):
                    load_evaluation_suite(copy, split="dev")


class SpotCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.suite = load_evaluation_suite(SUITE, split="holdout")

    def _detail(self, case, **values):
        return {"question": case["question"], **values}

    def test_disagreement_rules(self) -> None:
        answer = next(case for case in self.suite.rag_cases if case["expected_outcome"] == "answer")
        refusal = next(case for case in self.suite.rag_cases if case["expected_outcome"] == "refusal")
        self.assertEqual(["refusal_mismatch"], _disagreements(refusal, {"predicted_refusal": False}))
        self.assertEqual([], _disagreements(refusal, {"predicted_refusal": True}))
        self.assertIn("judge_correct_without_gold_evidence",
                      _disagreements(answer, {"predicted_refusal": False, "answer_correctness": 0.9, "recall_at_k": 0}))
        self.assertIn("judge_wrong_but_evidence_retrieved_and_verified",
                      _disagreements(answer, {"predicted_refusal": False, "answer_correctness": 0.2,
                                              "recall_at_k": 1, "verification_status": "verified"}))
        self.assertIn("verifier_passed_judge_unfaithful",
                      _disagreements(answer, {"predicted_refusal": False, "faithfulness": 0.1,
                                              "verification_status": "verified"}))

    def test_sample_is_seeded_twenty_percent_plus_disagreements(self) -> None:
        details = [self._detail(case, predicted_refusal=case["expected_outcome"] == "refusal",
                                answer_correctness=1.0, recall_at_k=1.0)
                   for case in self.suite.rag_cases]
        refusal = next(case for case in self.suite.rag_cases if case["expected_outcome"] == "refusal")
        details[[d["question"] for d in details].index(refusal["question"])]["predicted_refusal"] = False
        first = _spot_check(self.suite, details, seed="run-a")
        self.assertEqual(first, _spot_check(self.suite, details, seed="run-a"))
        self.assertEqual(10, len(first["sampled_case_ids"]))
        self.assertEqual([refusal["case_id"]], [item["case_id"] for item in first["disagreements"]])
        self.assertIn(refusal["case_id"], first["review_case_ids"])
        self.assertNotEqual(first["sampled_case_ids"], _spot_check(self.suite, details, seed="run-b")["sampled_case_ids"])

    def test_an_unscored_answer_keeps_the_run_as_failure_analysis(self) -> None:
        from app.services.eval_service import EvalMetricIncompleteError

        details = []
        for index, case in enumerate(self.suite.rag_cases):
            refusal = case["expected_outcome"] == "refusal"
            details.append(self._detail(case, question_id=f"q{index}", expected_refusal=refusal,
                                        predicted_refusal=refusal, answer_correctness=1.0,
                                        cited_chunk_ids=[] if refusal else ["c"]))
        answer = next(i for i, case in enumerate(self.suite.rag_cases) if case["expected_outcome"] == "answer")
        details[answer].update(predicted_refusal=True, cited_chunk_ids=[], citation_accuracy=None)
        exc = EvalMetricIncompleteError(
            metrics={"answer_correctness": 0.98}, details=details,
            incomplete=[{"question_id": f"q{answer}", "missing": ["citation_accuracy"],
                         "unscored_reasons": {"citation_accuracy": "no_valid_citations"}}],
        )
        payload = _unfinished_payload(self.suite, exc, agent_cases=[], smoke=0, pacer=None,
                                      skipped_cases=[], fixture_notes=[])
        self.assertEqual("failed", payload["status"])
        self.assertFalse(payload["candidate"]["written"])
        self.assertEqual("quality", payload["failure_analysis"]["kind"])
        row = payload["failure_analysis"]["incomplete"][0]
        self.assertEqual(self.suite.rag_cases[answer]["case_id"], row["case_id"])
        self.assertTrue(row["predicted_refusal"])
        self.assertEqual(len(self.suite.rag_cases), len(payload["failure_analysis"]["questions"]))
        self.assertIn(row["category"], payload["category_metrics"])
        self.assertIn(row["case_id"], [item["case_id"] for item in payload["spot_check"]["disagreements"]])
        self.assertEqual([row["case_id"]], [case["case_id"] for case in payload["cases"]])

    def test_category_metrics(self) -> None:
        details = [self._detail(case, predicted_refusal=case["expected_outcome"] == "refusal",
                                answer_correctness=0.5) for case in self.suite.rag_cases]
        metrics = _category_metrics(self.suite, details)
        self.assertEqual(6, metrics["unanswerable"]["cases"])
        self.assertEqual(1.0, metrics["unanswerable"]["refusal_agreement"])
        self.assertEqual(0.5, metrics["exact_term_numeric"]["answer_correctness"])


class PacingTest(unittest.TestCase):
    def test_candidate_and_judge_share_one_paced_gateway(self) -> None:
        import contextlib
        from unittest.mock import patch

        from app.config import settings

        runtime = {"llm_base_url": "https://gw.example/v1/", "llm_model": "deepseek-v4-flash", "llm_api_key": "k"}
        with (
            patch.object(settings, "eval_judge_base_url", "https://gw.example/v1"),
            patch.object(settings, "eval_judge_model", "glm-5.2"),
            contextlib.ExitStack() as stack,
        ):
            self.assertIsNone(_install_llm_pacing(stack, runtime, interval=0, cooldown=0))
            pacer = _install_llm_pacing(stack, runtime, interval=1.5, cooldown=30)
        self.assertEqual({"https://gw.example/v1/chat/completions": {"deepseek-v4-flash", "glm-5.2"}}, pacer.routes)
        pacer.records.extend([{"http_status": 200}, {"http_status": 429}, {"http_status": 502}])
        summary = _pacing_summary(pacer)
        self.assertEqual((3, 1, 1), (summary["requests"], summary["http_429"], summary["http_5xx"]))


class CandidateResilienceTest(unittest.TestCase):
    def test_candidate_route_keeps_retries_in_debug_environments(self) -> None:
        # Two strict dev runs died on one streamed 429: DEBUG had switched the
        # candidate's retry and circuit wrappers off.
        from unittest.mock import patch

        from app.config import settings
        from app.providers.registry import _resilience_enabled

        runtime = {"llm_provider": "openai", "llm_model": "deepseek-v4-flash"}
        with patch.object(settings, "debug", True):
            self.assertFalse(_resilience_enabled(runtime))
            self.assertTrue(_resilience_enabled(candidate_runtime(runtime)))
        self.assertNotIn("provider_resilience_enabled", runtime)


class ModelFamilyTest(unittest.TestCase):
    def test_families(self) -> None:
        self.assertEqual("deepseek", model_family("deepseek-v4-flash"))
        self.assertEqual("deepseek", model_family("DeepSeek-V4-Flash-0731"))
        self.assertEqual("glm", model_family("glm-5.2"))
        self.assertEqual("glm", model_family("GLM-5.2"))
        self.assertEqual("qwen", model_family("Qwen/Qwen3.5-122B-A10B"))
        self.assertEqual("openai", model_family("openai/gpt-oss-120b"))
        self.assertEqual("custom-judge", model_family("custom-judge"))


if __name__ == "__main__":
    unittest.main()
