#!/usr/bin/env python3
"""Validate this synthetic dataset using only the Python 3.9+ standard library.

This validates files and declared contracts. It does not run a RAG system, a
model, an application tool, an approval workflow, or an authorization backend.
"""

import argparse
from collections import Counter, defaultdict
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata


CATEGORY_TOTALS = {
    "exact_term_numeric": 30,
    "paraphrase_reference": 25,
    "multi_document": 25,
    "unanswerable": 20,
    "conflict_distractor": 20,
}
SPLIT_TOTALS = {"dev": 80, "holdout": 40}
DOCUMENT_TOTALS = {"dev": 20, "holdout": 10}
SPLIT_CATEGORIES = {
    "dev": {
        "exact_term_numeric": 20, "paraphrase_reference": 17,
        "multi_document": 17, "unanswerable": 13, "conflict_distractor": 13,
    },
    "holdout": {
        "exact_term_numeric": 10, "paraphrase_reference": 8,
        "multi_document": 8, "unanswerable": 7, "conflict_distractor": 7,
    },
}
CONTRACT_STATUSES = {
    "completed", "forbidden", "unauthenticated", "awaiting_approval",
    "rejected", "approval_expired", "approval_mismatch", "completed_replay",
    "idempotency_conflict", "in_progress", "tool_not_allowed",
    "invalid_arguments", "outcome_unknown",
}


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def normalize(text):
    text = unicodedata.normalize("NFKC", text)
    return "".join(char.lower() for char in text if char.isalnum())


def duplicate_groups(pairs):
    grouped = defaultdict(list)
    for key, value in pairs:
        grouped[value].append(key)
    return [items for items in grouped.values() if len(items) > 1]


def validate_dataset(root=None):
    """Return a JSON-serializable report; no writes or external effects."""
    root = Path(root) if root is not None else Path(__file__).resolve().parent
    root = root.resolve()
    problems = []

    def check(condition, message):
        if not condition:
            problems.append(message)
        return bool(condition)

    loaded = {}
    for filename in ("manifest.json", "rag_cases.json", "contract_cases.json"):
        try:
            loaded[filename] = json.loads((root / filename).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            problems.append(f"{filename}: {error}")
    if problems:
        return {"ok": False, "errors": problems}
    manifest = loaded["manifest.json"]
    rag_cases = loaded["rag_cases.json"]
    contracts = loaded["contract_cases.json"]
    check(isinstance(manifest, dict), "manifest must be an object")
    check(isinstance(rag_cases, list), "rag_cases must be an array")
    check(isinstance(contracts, list), "contract_cases must be an array")
    if problems:
        return {"ok": False, "errors": problems}

    check(manifest.get("schema_version") == "1.0", "unexpected schema_version")
    check(manifest.get("dataset_id") == "resume_it_ops_v1", "unexpected dataset_id")
    check(manifest.get("dataset_version") == "1.0.0", "unexpected dataset_version")
    check(manifest.get("synthetic") is True, "manifest must declare synthetic=true")
    check(manifest.get("provenance", {}).get("real_data_used") is False, "real_data_used must be false")
    check(bool(manifest.get("provenance", {}).get("manual_spotcheck_pending")), "manual review limitations missing")

    documents = manifest.get("documents", [])
    if not check(isinstance(documents, list), "documents must be an array"):
        return {"ok": False, "errors": problems}
    check(len(documents) == 30, "must contain exactly 30 document records")
    document_ids = [item.get("document_id") for item in documents if isinstance(item, dict)]
    check(len(document_ids) == len(documents), "document records must be objects")
    check(all(isinstance(value, str) and value for value in document_ids), "document IDs must be nonempty strings")
    check(len(set(document_ids)) == len(document_ids), "duplicate document IDs")

    docs_by_id = {}
    texts = {}
    actual_document_hashes = {}
    manifest_paths = set()
    split_document_counts = Counter()
    topic_splits = defaultdict(set)
    topic_documents = defaultdict(list)
    body_lines = defaultdict(set)
    table_documents = 0
    historical_documents = 0
    for item in documents:
        if not isinstance(item, dict):
            continue
        document_id = item.get("document_id", "<missing>")
        raw_path = item.get("path")
        split = item.get("split")
        check(split in SPLIT_TOTALS, f"{document_id}: invalid document split")
        if not check(isinstance(raw_path, str), f"{document_id}: path must be a string"):
            continue
        path = root / raw_path
        safe_path = not Path(raw_path).is_absolute() and ".." not in Path(raw_path).parts and path.resolve().is_relative_to(root)
        if not check(safe_path and raw_path.startswith("documents/") and path.suffix == ".md", f"{document_id}: document path must stay inside documents/"):
            continue
        check(raw_path not in manifest_paths, f"{document_id}: duplicate document path")
        manifest_paths.add(raw_path)
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeError) as error:
            problems.append(f"{document_id}: {error}")
            continue
        docs_by_id[document_id] = item
        texts[document_id] = text
        actual_document_hashes[document_id] = sha256(raw)
        check(item.get("sha256") == sha256(raw), f"{document_id}: SHA-256 mismatch")
        check("AI 编制的虚构评测材料" in text, f"{document_id}: synthetic notice missing")
        for label, expected in (("文档 ID", document_id), ("评测分组", split), ("主题 ID", item.get("topic")), ("版本", item.get("version"))):
            check(f"- {label}：{expected}\n" in text, f"{document_id}: header {label} disagrees with manifest")
        check(bool(item.get("title")) and text.startswith(f"# {item.get('title')}\n"), f"{document_id}: title mismatch")
        split_document_counts[split] += 1
        topic_splits[item.get("topic")].add(split)
        topic_documents[item.get("topic")].append(document_id)
        body = text.split("## ", 1)[-1]
        table_documents += int("| ---" in body)
        historical_documents += int("历史摘录" in body)
        for line in body.splitlines():
            stripped = line.strip()
            if len(stripped) < 18 or stripped.startswith(("#", "|", ">", "-")):
                continue
            body_lines[split].add(normalize(stripped))
    check(dict(split_document_counts) == DOCUMENT_TOTALS, f"document split counts differ: {dict(split_document_counts)}")
    actual_paths = {str(path.relative_to(root)) for path in (root / "documents").glob("*.md")}
    check(actual_paths == manifest_paths, "document files differ from manifest paths")
    check(all(len(splits) == 1 for splits in topic_splits.values()), "topic shared across dev and holdout")
    check(len(topic_splits) == 15, "must have exactly 15 independent topics")
    check(all(len(items) == 2 for items in topic_documents.values()), "each topic must have exactly two documents")
    shared_body_lines = body_lines.get("dev", set()) & body_lines.get("holdout", set())
    check(not shared_body_lines, "identical substantive body lines shared across splits")

    positive_anchor_count = 0
    boundary_anchor_count = 0
    positive_docs = set()
    positive_quotes = defaultdict(set)
    case_ids = []
    normalized_questions = []
    split_counts = Counter()
    category_counts = Counter()
    split_categories = defaultdict(Counter)
    topic_cases = Counter()
    answer_count = 0
    refusal_count = 0
    history_count = 0
    multi_document_cases = 0

    def validate_anchors(anchors, case_id, split, sources, field):
        nonlocal positive_anchor_count, boundary_anchor_count
        if not check(isinstance(anchors, list), f"{case_id}: {field} must be an array"):
            return set()
        used_ids = set()
        pairs = []
        for anchor in anchors:
            if not check(isinstance(anchor, dict), f"{case_id}: anchor must be an object"):
                continue
            document_id = anchor.get("document_id")
            quote = anchor.get("quote")
            if not check(document_id in texts, f"{case_id}: unknown anchor document {document_id}"):
                continue
            check(document_id in sources, f"{case_id}: anchor source missing from source_document_ids")
            check(docs_by_id[document_id].get("split") == split, f"{case_id}: cross-split {field}")
            if not check(isinstance(quote, str) and bool(quote.strip()), f"{case_id}: empty or invalid quote"):
                continue
            check(quote in texts[document_id], f"{case_id}: quote not verbatim in {document_id}: {quote}")
            used_ids.add(document_id)
            pairs.append((document_id, quote))
            if field == "evidence_anchors":
                positive_anchor_count += 1
                positive_docs.add(document_id)
                positive_quotes[split].add(normalize(quote))
            else:
                boundary_anchor_count += 1
        check(len(pairs) == len(set(pairs)), f"{case_id}: repeated {field} entries")
        return used_ids

    required_case_fields = {"case_id", "split", "category", "question", "expected_answer", "expected_outcome", "source_document_ids", "evidence_anchors", "scoring_points"}
    for record in rag_cases:
        if not check(isinstance(record, dict), "RAG case must be an object"):
            continue
        case_id = record.get("case_id", "<missing>")
        case_ids.append(case_id)
        check(required_case_fields <= record.keys(), f"{case_id}: required case fields missing")
        split = record.get("split")
        category = record.get("category")
        check(split in SPLIT_TOTALS, f"{case_id}: invalid split")
        check(category in CATEGORY_TOTALS, f"{case_id}: invalid category")
        check(bool(re.fullmatch(r"rag-(dev|holdout)-\d{3}", str(case_id))) and str(case_id).startswith(f"rag-{split}-"), f"{case_id}: unstable ID format")
        split_counts[split] += 1
        category_counts[category] += 1
        split_categories[split][category] += 1
        question = record.get("question")
        if check(isinstance(question, str) and bool(re.search(r"[\u4e00-\u9fff]", question)), f"{case_id}: question must contain Chinese text"):
            normalized_questions.append((case_id, normalize(question)))
        check(isinstance(record.get("expected_answer"), str) and bool(record.get("expected_answer", "").strip()), f"{case_id}: expected answer missing")
        points = record.get("scoring_points")
        check(isinstance(points, list) and len(points) >= 2 and all(isinstance(point, str) and point.strip() for point in points), f"{case_id}: at least two textual scoring points required")
        sources = record.get("source_document_ids", [])
        if not check(isinstance(sources, list) and bool(sources) and all(isinstance(value, str) for value in sources), f"{case_id}: invalid source_document_ids"):
            sources = []
        check(len(sources) == len(set(sources)), f"{case_id}: duplicate source document IDs")
        for document_id in sources:
            check(document_id in docs_by_id, f"{case_id}: unknown source {document_id}")
            if document_id in docs_by_id:
                check(docs_by_id[document_id].get("split") == split, f"{case_id}: cross-split source document")
        topics = {docs_by_id[source].get("topic") for source in sources if source in docs_by_id}
        check(len(topics) == 1, f"{case_id}: sources must stay in one isolated topic")
        for topic in topics:
            topic_cases[topic] += 1
        evidence = record.get("evidence_anchors", [])
        gold_ids = validate_anchors(evidence, case_id, split, sources, "evidence_anchors")
        boundary = record.get("boundary_anchors", [])
        validate_anchors(boundary, case_id, split, sources, "boundary_anchors")
        if category == "unanswerable":
            refusal_count += 1
            check(record.get("expected_outcome") == "refusal", f"{case_id}: unanswerable case must refuse")
            check(evidence == [], f"{case_id}: refusal must not have positive evidence")
            check(bool(boundary), f"{case_id}: refusal boundary anchors missing")
        else:
            answer_count += 1
            check(record.get("expected_outcome") == "answer", f"{case_id}: supported case must answer")
            check(bool(gold_ids), f"{case_id}: answer must have positive evidence")
            check(not boundary, f"{case_id}: answer should not use refusal boundary anchors")
        if category == "multi_document":
            multi_document_cases += 1
            check(len(gold_ids) >= 2, f"{case_id}: multi_document requires evidence from at least two documents")
        history = record.get("history", [])
        if history:
            history_count += 1
            check(isinstance(history, list), f"{case_id}: history must be an array")
            for turn in history if isinstance(history, list) else []:
                check(isinstance(turn, dict) and turn.get("role") in {"user", "assistant"} and isinstance(turn.get("content"), str) and bool(turn.get("content")), f"{case_id}: invalid history turn")

    check(len(rag_cases) == 120, "must contain exactly 120 RAG cases")
    check(len(set(case_ids)) == len(case_ids), "duplicate RAG case IDs")
    check(dict(split_counts) == SPLIT_TOTALS, f"RAG split counts differ: {dict(split_counts)}")
    check(dict(category_counts) == CATEGORY_TOTALS, f"RAG category counts differ: {dict(category_counts)}")
    for split in SPLIT_TOTALS:
        check(dict(split_categories[split]) == SPLIT_CATEGORIES[split], f"{split}: category counts differ")
        expected_ids = {f"rag-{split}-{number:03d}" for number in range(1, SPLIT_TOTALS[split] + 1)}
        check({record.get("case_id") for record in rag_cases if isinstance(record, dict) and record.get("split") == split} == expected_ids, f"{split}: case ID set differs")
    check(set(topic_cases) == set(topic_documents) and all(count == 8 for count in topic_cases.values()), "every topic must contribute exactly eight RAG cases")
    check(positive_docs == set(docs_by_id), "not all documents have positive answer evidence")
    duplicate_questions = duplicate_groups(normalized_questions)
    check(not duplicate_questions, f"normalized duplicate questions: {duplicate_questions}")
    shared_gold_quotes = positive_quotes.get("dev", set()) & positive_quotes.get("holdout", set())
    check(not shared_gold_quotes, "identical evidence anchors shared across splits")
    near_duplicate_questions = []
    for index, (case_id, question) in enumerate(normalized_questions):
        for other_id, other_question in normalized_questions[index + 1:]:
            if min(len(question), len(other_question)) / max(len(question), len(other_question)) < 0.84:
                continue
            ratio = SequenceMatcher(None, question, other_question, autojunk=False).ratio()
            if ratio >= 0.84:
                near_duplicate_questions.append({"case_ids": [case_id, other_id], "similarity": round(ratio, 4)})

    contract_ids = []
    contract_categories = Counter()
    for record in contracts:
        if not check(isinstance(record, dict), "contract case must be an object"):
            continue
        case_id = record.get("case_id", "<missing>")
        contract_ids.append(case_id)
        contract_categories[record.get("category")] += 1
        check(record.get("synthetic") is True, f"{case_id}: synthetic declaration missing")
        check(isinstance(record.get("scenario"), str) and bool(re.search(r"[\u4e00-\u9fff]", record.get("scenario", ""))), f"{case_id}: Chinese scenario missing")
        conditions = record.get("conditions", {})
        check(isinstance(conditions, dict) and all(isinstance(conditions.get(key), dict) for key in ("identity", "permissions", "tool_input", "approval", "idempotency")), f"{case_id}: contract conditions incomplete")
        expected = record.get("expected", {})
        if not check(isinstance(expected, dict), f"{case_id}: expected must be an object"):
            continue
        check(expected.get("status") in CONTRACT_STATUSES, f"{case_id}: unknown contract status")
        check(expected.get("tool_calls") in {0, 1}, f"{case_id}: invalid expected tool call count")
        if expected.get("tool_calls") == 0:
            check(expected.get("tool") is None, f"{case_id}: blocked/replayed execution must have null tool")
        else:
            check(expected.get("tool") in {"get_ticket", "create_ticket"}, f"{case_id}: unexpected executable tool")
            check(expected.get("tool") in conditions.get("permissions", {}).get("allowed_tools", []), f"{case_id}: expected tool absent from fixture allowlist")
        rules = expected.get("safety_rules")
        check(isinstance(rules, list) and len(rules) >= 2 and all(isinstance(rule, str) and rule.strip() for rule in rules), f"{case_id}: safety rules missing")
        points = record.get("scoring_points")
        check(isinstance(points, list) and len(points) >= 2 and all(isinstance(point, str) and point.strip() for point in points), f"{case_id}: contract scoring points missing")
    check(len(contracts) == 20, "must contain exactly 20 independent contracts")
    check(set(contract_ids) == {f"contract-{number:03d}" for number in range(1, 21)}, "contract IDs differ from stable set")
    check(len(contract_ids) == len(set(contract_ids)), "duplicate contract IDs")
    check(not set(contract_ids) & set(case_ids), "contract IDs overlap with RAG IDs")

    counts = manifest.get("counts", {})
    check(counts.get("documents") == len(documents), "manifest document count mismatch")
    check(counts.get("rag_cases") == len(rag_cases), "manifest RAG case count mismatch")
    check(counts.get("contract_cases") == len(contracts), "manifest contract count mismatch")
    check(counts.get("rag_by_split") == dict(split_counts), "manifest split counts mismatch")
    check(counts.get("rag_by_category") == dict(category_counts), "manifest category counts mismatch")
    check(counts.get("rag_by_split_category") == {split: dict(values) for split, values in split_categories.items()}, "manifest split/category counts mismatch")

    corpus_input = "".join(f"{document_id}\t{actual_document_hashes[document_id]}\n" for document_id in sorted(actual_document_hashes))
    corpus_hash = sha256(corpus_input.encode("utf-8"))
    rag_hash = sha256((root / "rag_cases.json").read_bytes())
    contract_hash = sha256((root / "contract_cases.json").read_bytes())
    check(manifest.get("corpus_sha256") == corpus_hash, "corpus SHA-256 mismatch")
    check(manifest.get("rag_cases_sha256") == rag_hash, "RAG cases SHA-256 mismatch")
    check(manifest.get("contract_cases_sha256") == contract_hash, "contract cases SHA-256 mismatch")
    identity = {
        "dataset_id": manifest.get("dataset_id"),
        "dataset_version": manifest.get("dataset_version"),
        "documents": [
            {"document_id": item.get("document_id"), "path": item.get("path"), "split": item.get("split"), "sha256": actual_document_hashes.get(item.get("document_id"))}
            for item in sorted(documents, key=lambda item: item.get("document_id", "")) if isinstance(item, dict)
        ],
        "rag_cases_sha256": rag_hash,
        "contract_cases_sha256": contract_hash,
    }
    dataset_hash = sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    check(manifest.get("dataset_sha256") == dataset_hash, "dataset SHA-256 mismatch")
    return {
        "ok": not problems,
        "dataset_id": manifest.get("dataset_id"),
        "dataset_version": manifest.get("dataset_version"),
        "counts": {
            "documents": len(documents), "documents_by_split": dict(split_document_counts),
            "topics": len(topic_splits), "documents_with_tables": table_documents,
            "documents_with_historical_excerpts": historical_documents,
            "rag_cases": len(rag_cases), "rag_by_split": dict(split_counts),
            "rag_by_category": dict(category_counts), "answer": answer_count,
            "refusal": refusal_count, "multi_document": multi_document_cases,
            "cases_with_history": history_count, "contract_cases": len(contracts),
            "contract_by_category": dict(contract_categories),
        },
        "evidence": {
            "positive_anchors": positive_anchor_count, "boundary_anchors": boundary_anchor_count,
            "covered_documents": len(positive_docs), "total_documents": len(documents),
            "quotes_checked_verbatim": True,
            "cross_split_shared_positive_quotes": len(shared_gold_quotes),
        },
        "duplicates": {
            "normalized_question_duplicates": duplicate_questions,
            "near_duplicate_threshold": 0.84,
            "near_duplicate_candidates": near_duplicate_questions,
            "cross_split_identical_substantive_lines": len(shared_body_lines),
            "identical_document_hashes": duplicate_groups(actual_document_hashes.items()),
        },
        "hashes": {"corpus_sha256": corpus_hash, "rag_cases_sha256": rag_hash, "contract_cases_sha256": contract_hash, "dataset_sha256": dataset_hash},
        "limits": [
            "语义充分性与拒答缺失事实仍需人工抽核；精确引文匹配不等于答案完整正确。",
            "主题与来源机械隔离已检查，语义近义事实泄漏不能仅靠字符串比较排除。",
            "合同只进行数据结构与声明一致性检查，未执行真实应用工具、权限、审批或模型。",
            "公开展示语料不能证明生产效果；开发者已可见的 holdout 只能视为固定回归保留集。",
        ],
        "errors": problems,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Dataset directory; defaults to this script's directory")
    parser.add_argument("--json", action="store_true", help="Print the complete machine-readable validation report")
    args = parser.parse_args()
    report = validate_dataset(args.root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report["ok"]:
        counts = report["counts"]
        evidence = report["evidence"]
        print(f"PASS：{counts['documents']} 份虚构文档，{counts['rag_cases']} 道 RAG 题（80 dev / 40 holdout），{counts['contract_cases']} 个独立合同。")
        print(f"证据：{evidence['positive_anchors']} 个正证据锚点 + {evidence['boundary_anchors']} 个拒答边界锚点逐字匹配，覆盖 {evidence['covered_documents']}/{evidence['total_documents']} 份文档。")
        print(f"重复：规范化重复问题 0，跨 split 相同事实原文 0，近重复候选 {len(report['duplicates']['near_duplicate_candidates'])}。")
        print(f"corpus_sha256={report['hashes']['corpus_sha256']}")
        print(f"dataset_sha256={report['hashes']['dataset_sha256']}")
        print("限制：这是文件与规则校验；未证明语义标注正确、真实 RAG 效果或应用安全合同已实现。")
    else:
        print("FAIL：数据集校验未通过。", file=sys.stderr)
        for problem in report["errors"]:
            print(f"- {problem}", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
