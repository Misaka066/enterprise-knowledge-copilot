"""Shared task, policy, experiment and acceptance eligibility checks."""

from difflib import SequenceMatcher
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from app.evaluation.resume_dataset import normalized_quote
from app.models.evaluation_platform import EvaluationSample, EvaluationTask


def validate_execution(
    kind,
    cases,
    generation,
    *,
    purpose="development",
    role=None,
    domain=None,
    selected=None,
    mode="end_to_end",
):
    if not generation and (kind in {"agent", "mixed"} or any(c.get("turns") for c in cases)):
        raise ValueError("scenario_generation_required")
    if purpose == "acceptance":
        if not domain:
            raise ValueError("acceptance_requires_shared_budget_domain")
        if selected:
            raise ValueError("acceptance_requires_complete_dataset")
        if (
            not generation
            or not cases
            or role not in {"core", "online"}
            or kind not in {"agent", "mixed", "rag"}
            or mode != "end_to_end"
        ):
            raise ValueError("acceptance_requires_full_labeled_dataset")


def validate_fixed_route(runtime):
    if any(runtime.get(key) for key in ("llm_fallback", "llm_fallbacks", "rerank_fallbacks")):
        raise ValueError("experiment_requires_fixed_route")


def validate_frozen_task(task):
    config = task.config
    if config.get("purpose") == "acceptance":
        validate_fixed_route(config.get("runtime") or {})
    validate_execution(
        task.kind,
        config.get("cases", []),
        config.get("run_generation"),
        purpose=config.get("purpose"),
        role=(config.get("evaluation_config") or {}).get("dataset_role"),
        domain=task.budget_domain_id,
        selected=config.get("selected_case_ids"),
        mode=config.get("mode", "end_to_end"),
    )


def _questions(case):
    return {
        q
        for turn in [case, *(case.get("turns") or [])]
        if (q := normalized_quote(turn.get("question") or "").casefold())
    }


def overlaps(cases, history):
    """Compare sources first. Never return questions or private source content."""
    samples, messages, questions = set(), set(), set()
    for old in history:
        if old.get("source_sample_id"):
            samples.add(str(old["source_sample_id"]))
        if old.get("source_message_id"):
            messages.add(str(old["source_message_id"]))
        questions.update(_questions(old))
    conflicts = []
    for case in cases:
        reason = None
        if str(case.get("source_sample_id")) in samples:
            reason = "source_sample"
        elif str(case.get("source_message_id")) in messages:
            reason = "source_message"
        else:
            texts = _questions(case)
            if texts & questions:
                reason = "question"
            elif any(
                min(len(q), len(other)) >= 12
                and 2 * min(len(q), len(other)) >= 0.92 * (len(q) + len(other))
                and SequenceMatcher(None, q, other).ratio() >= 0.92
                for q in texts
                for other in questions
            ):
                reason = "near_duplicate"
        if reason:
            conflicts.append({"case_id": case.get("case_id"), "reason": reason})
    return conflicts


async def development_conflicts(db, kb_id, cases, *, viewer=None):
    purpose = EvaluationTask.config["purpose"].as_string()
    snapshots = (await db.execute(
        select(EvaluationTask.id, EvaluationTask.config["cases"]).where(
            EvaluationTask.knowledge_base_id == kb_id,
            EvaluationTask.started_at.is_not(None),
            (purpose == "development") | purpose.is_(None),
        ).order_by(EvaluationTask.started_at.desc(), EvaluationTask.id)
    )).all()
    history = [case for _, snapshot in snapshots if snapshot for case in snapshot]
    ids = set()
    for row in [*cases, *history]:
        if row.get("source_sample_id"):
            try:
                ids.add(UUID(str(row["source_sample_id"])))
            except ValueError:
                # Imported legacy IDs are still compared literally by overlaps().
                continue
    sources = {}
    if ids:
        sources = {
            str(k): str(v)
            for k, v in (
                await db.execute(
                    select(EvaluationSample.id, EvaluationSample.source_message_id).where(
                        EvaluationSample.knowledge_base_id == kb_id, EvaluationSample.id.in_(ids)
                    )
                )
            ).all()
            if v
        }

    def linked(rows):
        return [
            {
                **c,
                "source_message_id": sources.get(
                    str(c.get("source_sample_id")), c.get("source_message_id")
                ),
            }
            for c in rows
        ]

    incoming = linked(cases)
    conflicts = overlaps(incoming, linked(history))
    if viewer is None or not conflicts:
        return conflicts

    # Use the same source-access check as GET /eval/tasks. Never weaken the
    # isolation gate because a historical task has become inaccessible.
    from app.services.evaluation_operations_service import validate_source_cases

    pending = {(row["case_id"], row["reason"]): row for row in conflicts}
    for task_id, snapshot in snapshots:
        if not pending:
            break
        if not snapshot:
            continue
        matched = {
            (row["case_id"], row["reason"]) for row in overlaps(incoming, linked(snapshot))
        } & pending.keys()
        if not matched:
            continue
        try:
            await validate_source_cases(db, viewer, snapshot, kb_id)
        except (HTTPException, ValueError):
            continue
        for key in matched:
            pending.pop(key)["source_task_id"] = str(task_id)
    return conflicts


class AcceptanceConflict(ValueError):
    def __init__(self, conflicts):
        super().__init__("development_acceptance_leakage")
        self.detail = {
            "code": str(self),
            "conflicts": conflicts,
            "message": "与开发历史重复，请修订题集后重新发布。冲突题号："
            + "、".join(str(c["case_id"]) for c in conflicts),
        }


async def require_isolation(db, kb_id, cases, *, viewer=None):
    conflicts = await development_conflicts(db, kb_id, cases, viewer=viewer)
    if conflicts:
        raise AcceptanceConflict(conflicts)
