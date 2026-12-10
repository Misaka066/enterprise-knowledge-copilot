"""Run deterministic ingestion gates and optional Presidio/Docling A/B checks."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import time

from app.ingestion.loader import load_and_parse
from app.ingestion.quality import evaluate_parsed_document
from app.ingestion.redaction import redact_parsed_document
from app.ingestion.upload_security import UnsafeUpload, scan_upload

_MIME = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".png": "image/png",
}
_PRESIDIO_MAP = {
    "EMAIL_ADDRESS": "EMAIL",
    "PHONE_NUMBER": "PHONE",
    "IP_ADDRESS": "IP_ADDRESS",
    "CREDIT_CARD": "BANK_CARD",
    "PERSON": "NAME",
}


def _score(expected: set[str], predicted: set[str]) -> tuple[int, int, int]:
    return len(expected & predicted), len(predicted - expected), len(expected - predicted)


def _metrics(counts: Counter) -> dict:
    tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    return {
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(2 * precision * recall / max(1e-12, precision + recall), 6),
    }


def _load_case(path: Path, kind: str):
    data = path.read_bytes()
    suffix = path.suffix.lower()
    scan = scan_upload(path.name, _MIME.get(suffix, ""), data)
    parsed = load_and_parse(path.name, scan.mime_type, data, parser_profile="fast")
    quality = evaluate_parsed_document(
        parsed,
        expected_pages=parsed.page_count,
    )
    return parsed, quality


def run_local(root: Path, cases: list[dict]) -> tuple[dict, dict[str, str]]:
    counts: Counter = Counter()
    outcomes: dict[str, str] = {}
    quality_counts: Counter = Counter()
    parse_durations: list[float] = []
    for case in cases:
        path = root / case["file"]
        expected = set(case.get("pii_types") or [])
        if case["kind"] == "malformed":
            try:
                _load_case(path, case["kind"])
            except (UnsafeUpload, RuntimeError, ValueError):
                outcomes[case["file"]] = "rejected"
            else:
                outcomes[case["file"]] = "unexpected_accept"
            continue
        started = time.monotonic()
        parsed, quality = _load_case(path, case["kind"])
        if case["kind"] in {"pdf", "docx"}:
            parse_durations.append(time.monotonic() - started)
        quality_counts[quality.status] += 1
        report = redact_parsed_document(parsed)
        predicted = set(report.counts)
        tp, fp, fn = _score(expected, predicted)
        counts.update(tp=tp, fp=fp, fn=fn)
        outcomes[case["file"]] = quality.status
    ordered = sorted(parse_durations)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] if ordered else 0.0
    return {
        "pii": _metrics(counts),
        "quality_outcomes": dict(quality_counts),
        "malformed_rejected": sum(value == "rejected" for value in outcomes.values()),
        "malformed_total": sum(case["kind"] == "malformed" for case in cases),
        "pdf_docx_p95_seconds": round(p95, 6),
    }, outcomes


def run_presidio(root: Path, cases: list[dict]) -> dict:
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpArtifacts, NlpEngine
    import spacy

    class BlankNlpEngine(NlpEngine):
        def __init__(self):
            self.nlp = spacy.blank("en")

        def load(self) -> None:
            return None

        def is_loaded(self) -> bool:
            return True

        def process_text(self, text: str, language: str):
            document = self.nlp(text)
            return NlpArtifacts(
                entities=[],
                tokens=document,
                tokens_indices=[token.idx for token in document],
                lemmas=[token.text.lower() for token in document],
                nlp_engine=self,
                language=language,
            )

        def process_batch(self, texts, language: str, **kwargs):
            del kwargs
            for text in texts:
                yield text, self.process_text(text, language)

        def is_stopword(self, word: str, language: str) -> bool:
            del language
            return self.nlp.vocab[word].is_stop

        def is_punct(self, word: str, language: str) -> bool:
            del language
            return self.nlp.vocab[word].is_punct

        def get_supported_entities(self):
            return []

        def get_supported_languages(self):
            return ["en"]

    analyzer = AnalyzerEngine(
        nlp_engine=BlankNlpEngine(),
        supported_languages=["en"],
    )
    counts: Counter = Counter()
    for case in cases:
        expected = set(case.get("pii_types") or [])
        if not expected or case["kind"] == "malformed":
            continue
        parsed, _ = _load_case(root / case["file"], case["kind"])
        text = "\n".join(block.text for block in parsed.blocks)
        predicted = {
            mapped
            for result in analyzer.analyze(text=text, language="en")
            if (mapped := _PRESIDIO_MAP.get(result.entity_type))
        }
        tp, fp, fn = _score(expected, predicted)
        counts.update(tp=tp, fp=fp, fn=fn)
    return _metrics(counts)


def run_docling(root: Path, cases: list[dict]) -> dict:
    from docling.document_converter import DocumentConverter

    converter = DocumentConverter()
    durations: list[float] = []
    successes = 0
    table_expected = table_detected = 0
    reading_order_expected = reading_order_correct = 0
    provenance_documents = 0
    candidates = [
        case for case in cases if case["kind"] in {"pdf", "docx"}
    ]
    for case in candidates:
        started = time.monotonic()
        try:
            result = converter.convert(root / case["file"])
            markdown = result.document.export_to_markdown()
        except Exception:
            continue
        durations.append(time.monotonic() - started)
        successes += 1
        try:
            items = [item for item, _level in result.document.iterate_items()]
            if items and all(getattr(item, "prov", None) for item in items):
                provenance_documents += 1
        except Exception:
            pass
        if case["file"] == "docx-order.docx":
            reading_order_expected += 1
            before = markdown.find("表格之前")
            table = markdown.find("项目")
            after = markdown.find("表格之后")
            if -1 < before < table < after:
                reading_order_correct += 1
        if int(case.get("table_rows") or 0) > 0 or "table" in case["file"]:
            table_expected += 1
            if "|" in markdown:
                table_detected += 1
    ordered = sorted(durations)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))] if ordered else None
    return {
        "documents": len(candidates),
        "successes": successes,
        "failure_rate": round(1 - successes / max(1, len(candidates)), 6),
        "table_detection_recall": round(table_detected / max(1, table_expected), 6),
        "table_cell_f1": None,
        "reading_order_accuracy": round(
            reading_order_correct / max(1, reading_order_expected), 6
        ),
        "provenance_coverage": round(
            provenance_documents / max(1, successes), 6
        ),
        "p95_seconds": round(p95, 3) if p95 is not None else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixtures", type=Path, default=Path(__file__).with_name("fixtures"))
    parser.add_argument("--presidio", action="store_true")
    parser.add_argument("--docling", action="store_true")
    parser.add_argument("--enforce-gates", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    manifest = json.loads((args.fixtures / "manifest.json").read_text(encoding="utf-8"))
    local, outcomes = run_local(args.fixtures, manifest["cases"])
    report = {
        "benchmark_version": manifest["version"],
        "fixture_count": len(manifest["cases"]),
        "local": local,
        "outcomes": outcomes,
    }
    if args.presidio:
        report["presidio"] = run_presidio(args.fixtures, manifest["cases"])
        report["presidio_f1_delta"] = round(
            report["presidio"]["f1"] - local["pii"]["f1"], 6
        )
        report["presidio_eligible"] = (
            report["presidio_f1_delta"] >= 0.03
            and report["presidio"]["recall"] >= local["pii"]["recall"]
        )
    if args.docling:
        report["docling"] = run_docling(args.fixtures, manifest["cases"])
        docling = report["docling"]
        baseline_p95 = max(0.001, local["pdf_docx_p95_seconds"])
        report["docling_eligible"] = (
            docling["failure_rate"] <= 0.01
            and docling["table_cell_f1"] is not None
            and docling["table_cell_f1"] >= 0.95
            and docling["reading_order_accuracy"] >= 0.98
            and docling["provenance_coverage"] == 1.0
            and (docling["p95_seconds"] or float("inf")) <= baseline_p95 * 2
        )
    output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
    print(output, end="")
    if args.enforce_gates:
        gates_pass = (
            report["fixture_count"] >= 30
            and local["malformed_rejected"] == local["malformed_total"]
            and local["pii"]["recall"] == 1.0
            and local["pii"]["precision"] >= 0.99
        )
        if args.presidio:
            gates_pass = gates_pass and report["presidio_eligible"]
        if args.docling:
            gates_pass = gates_pass and report["docling_eligible"]
        raise SystemExit(0 if gates_pass else 1)


if __name__ == "__main__":
    main()
