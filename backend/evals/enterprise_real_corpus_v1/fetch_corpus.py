"""从 GitLab Handbook（CC BY-SA 4.0）按固定 commit SHA 拉取真实大企业运营文档。

覆盖 IT、Security、People/HR、Finance、Legal 五大企业职能部门，构建非饱和的
真实大企业知识库评测语料（80 篇实质长篇文档，目标 ~1,000–1,800 chunks），
严格拆分为 dev (40 篇) 与 holdout (40 篇)。

运行（在 backend/ 目录）：
    PYTHONPATH=. uv run --locked python evals/enterprise_real_corpus_v1/fetch_corpus.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import urllib.parse
import urllib.request
from typing import Any

from app.ingestion.chunker import chunk_document
from app.ingestion.loader import load_and_parse

ROOT = Path(__file__).resolve().parent
DOCS_DIR = ROOT / "documents"
PROJECT = "gitlab-com%2Fcontent-sites%2Fhandbook"
BASE_API = f"https://gitlab.com/api/v4/projects/{PROJECT}"
PINNED_SHA = "8fbd57c14d39b64a0bbac86ad8b3d5922797d6f1"
LICENSE = "CC-BY-SA-4.0"

DEPT_TREES: list[tuple[str, list[str], int]] = [
    (
        "security",
        [
            "content/handbook/security/policies_and_standards",
            "content/handbook/security/security-and-technology-policies",
            "content/handbook/security/best-practices",
        ],
        16,
    ),
    ("it", ["content/handbook/business-technology"], 16),
    ("people", ["content/handbook/people-group"], 16),
    ("finance", ["content/handbook/finance"], 16),
    ("legal", ["content/handbook/legal"], 16),
]

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_TITLE_RE = re.compile(r'^title\s*:\s*["\']?(.*?)["\']?\s*$', re.MULTILINE)
_SHORTCODE_RE = re.compile(r"\{\{[%<].*?[%>]\}\}", re.DOTALL)


def _get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_raw_file(repo_path: str) -> str:
    encoded = urllib.parse.quote(repo_path, safe="")
    url = f"{BASE_API}/repository/files/{encoded}/raw?ref={PINNED_SHA}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _list_md_paths(tree_path: str) -> list[str]:
    paths: list[str] = []
    for page in (1, 2):
        q = urllib.parse.urlencode(
            {"path": tree_path, "recursive": "true", "per_page": 100, "page": page, "ref": PINNED_SHA}
        )
        items = _get_json(f"{BASE_API}/repository/tree?{q}")
        if not items:
            break
        for item in items:
            if item.get("type") == "blob" and str(item.get("path", "")).endswith(".md"):
                paths.append(str(item["path"]))
        if len(items) < 100:
            break
    return paths


def _clean_handbook_md(raw: str, fallback_title: str) -> tuple[str, str]:
    title = fallback_title
    body = raw
    m = _FRONTMATTER_RE.match(raw)
    if m:
        tm = _TITLE_RE.search(m.group(1))
        if tm and tm.group(1).strip():
            title = tm.group(1).strip()
        body = raw[m.end() :]
    body = _SHORTCODE_RE.sub("", body).strip()
    if not body.startswith("# "):
        body = f"# {title}\n\n{body}"
    return title, body + "\n"


def _fetch_candidate(dept: str, repo_path: str) -> dict[str, Any] | None:
    try:
        raw = _get_raw_file(repo_path)
    except Exception:
        return None
    slug = Path(repo_path).stem
    if slug == "_index":
        slug = Path(repo_path).parent.name
    title, cleaned = _clean_handbook_md(raw, slug.replace("-", " ").title())
    size = len(cleaned.encode("utf-8"))
    # 筛选实质长篇企业文档（3.5KB - 28KB），保证有充足多章节内容又避免单篇超巨型表压偏统计
    if not (3500 <= size <= 28000):
        return None
    if cleaned.count("\n## ") < 2:
        return None
    parsed = load_and_parse(f"{slug}.md", "text/markdown", cleaned.encode("utf-8"))
    drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
    if not (4 <= len(drafts) <= 45):
        return None
    return {
        "dept": dept,
        "repo_path": repo_path,
        "title": title,
        "content": cleaned,
        "bytes": size,
        "chunk_count": len(drafts),
        "source_url": f"https://gitlab.com/gitlab-com/content-sites/handbook/-/blob/{PINNED_SHA}/{repo_path}",
    }


def main() -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    for old in DOCS_DIR.glob("*.md"):
        old.unlink()

    selected: list[dict[str, Any]] = []
    for dept, trees, target_count in DEPT_TREES:
        candidate_paths: list[str] = []
        for tree in trees:
            candidate_paths.extend(_list_md_paths(tree))
        candidate_paths = sorted(set(candidate_paths))
        # 优先选取非 _index.md 的正文文档，再补充 _index.md
        candidate_paths.sort(key=lambda p: (p.endswith("/_index.md"), p))
        pool = candidate_paths[: max(target_count * 4, 48)]
        print(f"[{dept}] probing {len(pool)} of {len(candidate_paths)} md files...", flush=True)
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda p: _fetch_candidate(dept, p), pool))
        kept = [r for r in results if r is not None]
        # 按路径确定性排序并截取 target_count
        kept.sort(key=lambda r: r["repo_path"])
        chosen = kept[:target_count]
        print(
            f"[{dept}] kept {len(chosen)} docs, chunks={sum(x['chunk_count'] for x in chosen)}",
            flush=True,
        )
        selected.extend(chosen)

    # 每个部门内按奇偶索引均衡切分 dev / holdout，确保两 split 主题分布完全对齐且零文档重叠
    dept_counter: dict[str, int] = {}
    records: list[dict[str, Any]] = []
    for item in selected:
        dept = item["dept"]
        idx = dept_counter.get(dept, 0)
        dept_counter[dept] = idx + 1
        split = "dev" if idx % 2 == 0 else "holdout"
        doc_id = f"ENT-{dept.upper()[:3]}-{split.upper()[:3]}-{idx // 2 + 1:02d}"
        filename = f"{doc_id}.md"
        raw_bytes = item["content"].encode("utf-8")
        (DOCS_DIR / filename).write_bytes(raw_bytes)
        records.append(
            {
                "document_id": doc_id,
                "path": f"documents/{filename}",
                "split": split,
                "department": dept,
                "topic": dept,
                "format": "md",
                "title": item["title"],
                "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "bytes": item["bytes"],
                "chunk_count_500t": item["chunk_count"],
                "source_repo": "gitlab-com/content-sites/handbook",
                "source_commit": PINNED_SHA,
                "source_path": item["repo_path"],
                "source_url": item["source_url"],
                "license": LICENSE,
            }
        )

    (ROOT / "sources.json").write_text(
        json.dumps(
            {
                "source_repo": "gitlab-com/content-sites/handbook",
                "pinned_commit": PINNED_SHA,
                "license": LICENSE,
                "total_docs": len(records),
                "dev_docs": sum(1 for r in records if r["split"] == "dev"),
                "holdout_docs": sum(1 for r in records if r["split"] == "holdout"),
                "dev_chunks_500t": sum(r["chunk_count_500t"] for r in records if r["split"] == "dev"),
                "holdout_chunks_500t": sum(r["chunk_count_500t"] for r in records if r["split"] == "holdout"),
                "documents": records,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        f"\nDone! Total={len(records)} docs | "
        f"dev={sum(1 for r in records if r['split'] == 'dev')} docs "
        f"({sum(r['chunk_count_500t'] for r in records if r['split'] == 'dev')} chunks) | "
        f"holdout={sum(1 for r in records if r['split'] == 'holdout')} docs "
        f"({sum(r['chunk_count_500t'] for r in records if r['split'] == 'holdout')} chunks)"
    )


if __name__ == "__main__":
    main()
