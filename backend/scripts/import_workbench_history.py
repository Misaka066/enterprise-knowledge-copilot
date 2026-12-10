"""将隔离调优库的合成评测历史导入日常评测台，不消费模型或复制费用账本。"""
import asyncio
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
# Direct script invocation needs the repository path before application imports.
from app.models.evaluation_platform import EvaluationTask, EvaluationIssue  # noqa: E402
from app.models.knowledge_base import KnowledgeBase  # noqa: E402
from app.models.permission import Permission  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.workspace import Workspace  # noqa: E402
from app.services.evaluation_platform_service import public_runtime  # noqa: E402
from app.evaluation.provenance import sha256  # noqa: E402


def issue_payload(issue, mapping, kb_id, *, legacy=False):
    fix = public_runtime(issue.fix)
    if fix.get("candidate_task_id") and not legacy:
        source_id = uuid.UUID(fix["candidate_task_id"])
        if source_id not in mapping:
            raise RuntimeError("issue_candidate_not_imported")
        fix = {**fix, "candidate_task_id": str(mapping[source_id]),
               "source_candidate_task_id": str(source_id)}
    if issue.regression_task_id and issue.regression_task_id not in mapping:
        raise RuntimeError("issue_regression_not_imported")
    return dict(knowledge_base_id=kb_id, task_id=mapping[issue.task_id],
                case_id=issue.case_id, category=issue.category, status=issue.status,
                note=issue.note, fix=fix, regression_task_id=mapping.get(issue.regression_task_id),
                created_at=issue.created_at)


def reconcile_issue(current, expected, legacy):
    actual = {key: getattr(current, key) for key in expected}
    if actual == expected:
        return
    # Repair only the exact initial import payload. Changed source or target
    # evidence must never be silently replaced by a later import.
    if actual == legacy and expected != legacy:
        current.fix = expected["fix"]
        return
    raise RuntimeError("imported_issue_conflict")


async def main():
    source_url = dotenv_values(ROOT / ".runtime/evaluation-workbench-v2.env")["DATABASE_URL"]
    target_url = dotenv_values(ROOT / ".runtime/eval-history-view.env")["DATABASE_URL"]
    if source_url == target_url or not source_url.endswith("/eval_workbench_tuning"):
        raise RuntimeError("separate_tuning_source_required")
    source_engine = create_async_engine(source_url, echo=False)
    target_engine = create_async_engine(target_url, echo=False)
    try:
        async with async_sessionmaker(source_engine)() as source:
            await source.execute(text("SET TRANSACTION READ ONLY"))
            originals = list(await source.scalars(select(EvaluationTask).order_by(EvaluationTask.created_at)))
            issues = list(await source.scalars(select(EvaluationIssue)))
            if any(t.status in {"queued", "running", "cancel_requested"} for t in originals):
                raise RuntimeError("unfinished_source_task")
            # This export is intentionally restricted to the synthetic tuning
            # workspace; never make arbitrary private source samples visible.
            for task in originals:
                for case in task.config.get("cases", []):
                    if any(case.get(k) for k in ("source_sample_id", "source_message_id", "feedback_case_id")):
                        raise RuntimeError("live_source_import_requires_separate_authorization")
            async with async_sessionmaker(target_engine, expire_on_commit=False)() as db:
                async with db.begin():
                    admin = await db.scalar(select(User).where(User.email == "admin@example.com", User.is_active.is_(True)))
                    if not admin or admin.role != "admin":
                        raise RuntimeError("active_target_admin_required")
                    workspace = await db.scalar(select(Workspace).where(Workspace.owner_id == admin.id,
                                                                        Workspace.workspace_type == "personal"))
                    kb = await db.scalar(select(KnowledgeBase).where(KnowledgeBase.slug == "evaluation-workbench-history"))
                    if kb is None:
                        kb = KnowledgeBase(workspace_id=workspace.id, slug="evaluation-workbench-history",
                            name="评测结果归档", description="隔离调优库完整历史：原始回答、执行轨迹与评分。导入不产生新模型费用，也不代表重新验收。")
                        db.add(kb)
                        await db.flush()
                        db.add(Permission(user_id=admin.id, knowledge_base_id=kb.id, level="owner", can_consume_ai=False))
                    mapping = {t.id: uuid.uuid5(kb.id, str(t.id)) for t in originals}
                    imported = []
                    for task in originals:
                        original_config = public_runtime(task.config)
                        original_summary = public_runtime(task.summary)
                        results = public_runtime(task.results)
                        identity = sha256({"config": original_config, "summary": original_summary,
                                           "results": results, "status": task.status,
                                           "spent": str(task.spent_cost_usd), "error": task.error})
                        current = await db.get(EvaluationTask, mapping[task.id])
                        if current:
                            if current.config.get("source_payload_hash") != identity:
                                raise RuntimeError("imported_history_conflict")
                        else:
                            current = EvaluationTask(id=mapping[task.id], knowledge_base_id=kb.id,
                                workspace_id=workspace.id, requested_by_id=admin.id,
                                kind=task.kind, status=task.status,
                                # No cross-database FK or execution/budget lease
                                # is copied. Frozen inputs remain provenance.
                                config={"source_kind": "workbench_history_import", "mode": "imported_history",
                                    "purpose": "historical_evidence", "source_task_id": str(task.id),
                                    "source_database": "eval_workbench_tuning", "source_payload_hash": identity,
                                    "source_config": original_config, "cases": original_config.get("cases", []),
                                    "evaluation_config": original_config.get("evaluation_config", {})},
                                summary={**original_summary, "provenance": {
                                    **(original_summary.get("provenance") or {}), "source_kind": "workbench_history_import",
                                    "source_task_id": str(task.id), "imported_at": datetime.now(timezone.utc).isoformat(),
                                    "historical_cost_usd": str(task.spent_cost_usd), "new_model_calls": 0,
                                    "source_summary": original_summary}}, results=results,
                                max_cost_usd=task.max_cost_usd, spent_cost_usd=task.spent_cost_usd,
                                reserved_cost_usd=0, error=task.error,
                                idempotency_key=f"tuning-history:{task.id}",
                                created_at=task.created_at, started_at=task.started_at, finished_at=task.finished_at)
                            db.add(current)
                        imported.append({"source_task_id": str(task.id), "task_id": str(current.id),
                                         "kind": task.kind, "status": task.status, "results": len(results),
                                         "source_payload_hash": identity})
                    await db.flush()
                    for issue in issues:
                        if issue.task_id not in mapping:
                            continue
                        issue_id = uuid.uuid5(kb.id, str(issue.id))
                        expected = issue_payload(issue, mapping, kb.id)
                        current_issue = await db.get(EvaluationIssue, issue_id)
                        if current_issue is None:
                            db.add(EvaluationIssue(id=issue_id, **expected))
                        else:
                            reconcile_issue(current_issue, expected, issue_payload(issue, mapping, kb.id, legacy=True))
                report = {"knowledge_base_id": str(kb.id), "knowledge_base_name": kb.name,
                          "target_database": "ekc", "model_calls": 0, "ledger_entries_copied": 0,
                          "tasks": imported, "issues": len(issues)}
                (ROOT / "output/evaluation-workbench-v2/daily-history-import.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2))
                print(json.dumps({k: v for k, v in report.items() if k != "tasks"}, ensure_ascii=False))
                print(f"导入任务数：{len(imported)}；逐题记录数：{sum(t['results'] for t in imported)}")
    finally:
        await source_engine.dispose()
        await target_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
