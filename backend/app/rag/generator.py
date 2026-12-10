"""生成后的引用对齐。"""
import re

from app.retrieval.vector_search import Candidate

CITATION_RE = re.compile(r"\[(\d+)\]")
FALLBACK_NO_CONTEXT = "本轮未检索到可用资料，暂时无法回答。请核对知识库范围或换一种问法。"
FALLBACK_NOT_GROUNDED = "本轮已检索到候选资料，但尚未确认能支持回答的依据，暂时无法回答。请核对相关文档或补充问题条件。"


def align_citations(answer: str, candidates: list[Candidate]) -> list[Candidate]:
    seen: set[int] = set()
    aligned: list[Candidate] = []
    for match in CITATION_RE.finditer(answer):
        idx = int(match.group(1))
        if idx in seen or idx < 1 or idx > len(candidates):
            continue
        seen.add(idx)
        aligned.append(candidates[idx - 1])
    return aligned


def normalize_citations(answer: str, candidates: list[Candidate]) -> tuple[str, list[Candidate]]:
    """Number verified references by appearance to match the delivered sources."""
    indexes: dict[int, int] = {}

    def renumber(match: re.Match) -> str:
        old = int(match.group(1))
        if not 1 <= old <= len(candidates):
            return match.group(0)
        if old not in indexes:
            indexes[old] = len(indexes) + 1
        return f"[{indexes[old]}]"

    normalized = CITATION_RE.sub(renumber, answer)
    return normalized, [candidates[index - 1] for index in indexes]
