"""独立评测队列；启动 arq app.worker.evaluation.WorkerSettings。"""

import asyncio
import uuid
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from contextvars import ContextVar
from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import select, update
from app.config import settings
from app.db import SessionLocal
from app.models.evaluation_platform import (
    EvaluationTask,
    KnowledgeSnapshot,
    RegressionPolicy,
    EvaluationEvent,
)
from app.models.user import User
from app.models.knowledge_base import KnowledgeBase
from app.observability.cost_context import (
    CostAttribution,
    set_cost_attribution,
    reset_cost_attribution,
)
from app.services.evaluation_platform_service import public_runtime, runtime_for, submit_task
from app.schemas.evaluation_platform import TaskInput


DISPATCH_ERROR_CODES = frozenset(
    {
        "experiment_requires_fixed_route",
        "scenario_generation_required",
        "acceptance_requires_shared_budget_domain",
        "acceptance_requires_complete_dataset",
        "acceptance_requires_full_labeled_dataset",
        "development_acceptance_leakage",
        "event_snapshot_unavailable",
        "agent_suite_changed",
        "event_configuration_superseded",
        "dataset_version_not_found",
        "dataset_scope_mismatch",
        "snapshot_required",
        "input_unavailable",
        "embedding_identity_mismatch",
        "embedding_identity_unverified",
        "snapshot_graphrag_unsupported",
        "baseline_scope_mismatch",
        "idempotency_conflict",
        "evaluation_actor_inactive",
        "configuration_changed",
        "judge_configuration_changed",
        "execution_revision_changed",
        "baseline_incompatible_provenance",
        "evaluation_execution_revoked",
        "evaluation_budget_exceeded",
        "evaluation_domain_budget_exceeded",
        "provider_model_mismatch",
        "experiment_configuration_changed",
        "replay_source_changed",
        "eval_judge_not_configured",
        "eval_judge_incomplete",
        "eval_judge_pricing_not_configured",
        "eval_judge_connection_unresolved",
        "eval_judge_not_independent",
        "acceptance_initiator_invalid",
        "acceptance_dedicated_workspace_required",
        "acceptance_eval_cost_limit_required",
        "acceptance_workspace_scope_mismatch",
        "acceptance_workspace_consumption_disabled",
        "acceptance_budget_not_bound",
        "acceptance_cost_actor_mismatch",
        "acceptance_fixed_route_required",
        "acceptance_text_parser_required",
        "acceptance_approved_route_required",
        "acceptance_approved_rerank_required",
        "acceptance_approved_verifier_required",
        "acceptance_call_pending",
        "acceptance_cost_unknown",
        "acceptance_budget_exceeded",
        "acceptance_reservation_exceeded",
        "acceptance_task_contract_missing",
        "acceptance_release_image_digest_required",
        "acceptance_release_source_tree_required",
        "acceptance_purpose_invalid",
        "execution_image_changed",
        "execution_source_tree_changed",
        "knowledge_base_access_denied",
        "workspace_access_denied",
        "ai_consume_permission_required",
        "demo_capability_denied",
    }
)


def dispatch_error_code(exc):
    """Expose stable known errors without provider text, URLs or credentials."""
    detail = getattr(exc, "detail", None)
    candidate = detail.get("code") if isinstance(detail, dict) else str(exc)
    return candidate if candidate in DISPATCH_ERROR_CODES else "dispatch_failed"


active_task = ContextVar("evaluation_task", default=None)


def scoring_manifest(manifest):
    return [item for item in (manifest or []) if str(item.get("prompt_id", "")).startswith("eval_")]


def now():
    return datetime.now(timezone.utc)


async def _validated_snapshot(db, task, runtime):
    from app.services.data_platform_service import validate_snapshot

    snapshot = await db.get(KnowledgeSnapshot, task.snapshot_id) if task.snapshot_id else None
    if snapshot is None or snapshot.knowledge_base_id != task.knowledge_base_id:
        raise RuntimeError("input_unavailable")
    return snapshot, tuple(await validate_snapshot(db, snapshot, runtime))


async def _agent_scopes(db, task, user, cases, runtime):
    from app.deps import require_kb_ai_consume, require_kb_permission
    from app.evaluation.agent_contracts import fixture_ids
    from app.evaluation.agent_scenarios import agent_case_fixture_id, agent_case_uses_snapshot
    from app.services.agent_run_service import EvaluationKnowledgeScope

    frozen = [case["case_id"] for case in cases if agent_case_uses_snapshot(case)]
    if not frozen:
        return {}
    await require_kb_permission(task.knowledge_base_id, user, db, levels=("owner",))
    await require_kb_ai_consume(task.knowledge_base_id, user, db)
    snapshot, versions = await _validated_snapshot(db, task, runtime)
    return {
        key: EvaluationKnowledgeScope(
            task_id=task.id, fixture_kb_id=fixture_ids(agent_case_fixture_id(task.id, key))[2],
            source_kb_id=task.knowledge_base_id, snapshot_id=snapshot.id, version_ids=versions,
            business_date=snapshot.business_date,
        ) for key in frozen
    }


async def _cleanup_interrupted_agent(db, task):
    from app.evaluation.agent_contracts import cleanup_agent_fixtures, fixture_ids
    from app.evaluation.agent_scenarios import agent_case_fixture_id
    from app.models.workspace import Workspace

    if task.kind not in {"agent_contract", "agent", "mixed"}:
        return
    ids = [task.id] if task.kind == "agent_contract" else [
        agent_case_fixture_id(task.id, case["case_id"]) for case in task.config.get("cases", [])
        if case.get("kind", task.kind) == "agent"
    ]
    source = await db.get(KnowledgeBase, task.knowledge_base_id)
    for fixture in ids:
        actor_id, workspace_id, kb_id = fixture_ids(fixture)
        workspace = await db.get(Workspace, workspace_id)
        if workspace is None:
            continue
        kb = await db.get(KnowledgeBase, kb_id)
        if (workspace.workspace_type != "evaluation" or workspace.owner_id != actor_id
                or kb_id == task.knowledge_base_id or (source and source.workspace_id == workspace_id)
                or (kb and kb.workspace_id != workspace_id)):
            raise RuntimeError("invalid_evaluation_fixture")
        await cleanup_agent_fixtures(db, fixture)


async def guard():
    active = active_task.get()
    if active is None:
        return
    async with SessionLocal() as db:
        t = await db.get(EvaluationTask, active[0])
        if not t or t.execution_token != active[1] or t.status != "running":
            raise RuntimeError("evaluation_execution_revoked")
        u = await db.get(User, t.requested_by_id)
        if not u or not u.is_active or u.is_demo or getattr(u, "is_evaluation_fixture", False):
            raise RuntimeError("evaluation_actor_inactive")
        from app.services.evaluation_platform_service import dataset_requires_snapshot

        if dataset_requires_snapshot(t.kind, t.config.get("cases", [])):
            await _validated_snapshot(db, t, t.config.get("runtime"))
        from app.deps import require_kb_permission, require_kb_ai_consume

        await require_kb_permission(t.knowledge_base_id, u, db, levels=("owner",))
        await require_kb_ai_consume(t.knowledge_base_id, u, db)
        from app.services.evaluation_operations_service import validate_source_cases
        await validate_source_cases(db, u, t.config.get("cases", []), t.knowledge_base_id)


async def run_evaluation(ctx, task_id):
    from app.services.evaluation_experiment_service import sync_experiment
    tid = uuid.UUID(task_id)
    async with SessionLocal() as db:
        t = await db.get(EvaluationTask, tid, with_for_update=True)
        if not t or t.status != "queued":
            return
        experiment_id = t.experiment_id
        t.status = "running"
        t.execution_token += 1
        t.started_at = now()
        t.heartbeat_at = now()
        token = t.execution_token
        await db.commit()
    active = active_task.set((tid, token))

    async def heartbeat():
        while True:
            await asyncio.sleep(10)
            async with SessionLocal() as db:
                await db.execute(
                    update(EvaluationTask)
                    .where(
                        EvaluationTask.id == tid,
                        EvaluationTask.execution_token == token,
                        EvaluationTask.status == "running",
                    )
                    .values(heartbeat_at=now())
                )
                await db.commit()

    heart = asyncio.create_task(heartbeat())

    async def checkpoint(result):
        await guard()
        async with SessionLocal() as db:
            row = await db.get(EvaluationTask, tid, with_for_update=True)
            if row.execution_token != token or row.status != "running":
                raise RuntimeError("evaluation_execution_revoked")
            row.results = [*row.results, result]
            await db.commit()

    attribution = None
    try:
        await guard()
        async with SessionLocal() as db:
            t = await db.get(EvaluationTask, tid)
            u = await db.get(User, t.requested_by_id)
            kb = await db.get(KnowledgeBase, t.knowledge_base_id)
            from app.evaluation.eligibility import validate_frozen_task, require_isolation
            validate_frozen_task(t)
            if t.config.get("purpose") == "acceptance":
                await require_isolation(db, kb.id, t.config["cases"])
            runtime = await runtime_for(db, kb, u)
            if t.experiment_id:
                from app.models.evaluation_platform import EvaluationExperiment
                from app.services.evaluation_experiment_service import resolve_experiment_variant
                experiment = await db.get(EvaluationExperiment, t.experiment_id)
                variant = next(v for v in experiment.definition["variants"] if v["label"] == t.config["variant"])
                runtime = await resolve_experiment_variant(db, u, experiment, variant, base=runtime)
            acceptance_mode = bool(t.config.get("acceptance_mode"))
            from app.models.acceptance_budget import WorkspaceAcceptanceBudget
            cap = await db.get(WorkspaceAcceptanceBudget, kb.workspace_id)
            if cap is not None and cap.purpose == 'quality' and not acceptance_mode:
                raise RuntimeError("acceptance_task_contract_missing")
            if acceptance_mode and (cap is None or cap.purpose != 'quality'):
                raise RuntimeError('acceptance_purpose_invalid')
            if acceptance_mode:
                from app.services.acceptance_runtime_service import validate_acceptance_runtime
                await validate_acceptance_runtime(db, kb, u, runtime)
            from app.evaluation.provenance import prompt_manifest, sha256
            from app.services.eval_service import _judge_runtime

            judge = _judge_runtime(runtime, strict=False) if t.config["run_generation"] else None
            from app.services.evaluation_platform_service import validate_execution_identity
            validate_execution_identity(t, runtime)
            attribution = set_cost_attribution(
                CostAttribution(
                    user_id=u.id,
                    workspace_id=kb.workspace_id,
                    request_id=str(tid),
                    logical_request_key=f"eval:{tid}",
                )
            )
            if t.config.get("mode") == "replay":
                from app.evaluation.replay import run_module_replay
                from app.services.evaluation_operations_service import validate_source_cases
                from app.retrieval.snapshot_scope import use_snapshot_versions
                source = await db.get(EvaluationTask, uuid.UUID(t.config["source_task_id"]))
                if not source or sha256(source.results) != experiment.definition["source_results_hash"]:
                    raise RuntimeError("replay_source_changed")
                await validate_source_cases(db, u, source.config.get("cases", []), kb.id)
                ids = (await _validated_snapshot(db, t, runtime))[1] if t.snapshot_id else []
                # Recall opens independent read sessions and cannot inherit
                # the source/snapshot validation transaction.
                await db.commit()
                with use_snapshot_versions(ids):
                    summary = await run_module_replay(db, cases=t.config["cases"], source_cases=source.results,
                        module=t.config["module"], runtime_settings=runtime,
                        quality_config=t.config.get("evaluation_config", {}), kb_ids=[kb.id],
                        variant_parameters=variant["parameters"])
                for result in summary["cases"]:
                    await checkpoint(result)
                summary["scope"] = "module_replay"
                runid = None
            elif t.kind == "agent":
                from app.evaluation.agent_scenarios import run_agent_scenarios
                scopes = await _agent_scopes(db, t, u, t.config["cases"], runtime)
                summary = await run_agent_scenarios(db, task_id=tid, cases=t.config["cases"],
                    knowledge_scopes=scopes,
                    runtime_settings=runtime, quality_config=t.config.get("evaluation_config", {}),
                    on_case_completed=checkpoint)
                runid = None
            elif t.kind == "mixed":
                from app.evaluation.agent_scenarios import aggregate_scenario_quality, run_agent_scenarios
                from app.evaluation.rag_scenarios import run_rag_scenarios
                from app.retrieval.snapshot_scope import use_snapshot_versions
                from app.retrieval.applicability import use_business_date
                chunks = []
                config = t.config
                rag_cases = [c for c in config["cases"] if c["kind"] == "rag"]
                agent_cases = [c for c in config["cases"] if c["kind"] == "agent"]
                if rag_cases:
                    snap, ids = await _validated_snapshot(db, t, runtime)
                    with use_snapshot_versions(ids), use_business_date(snap.business_date):
                        chunks.append(await run_rag_scenarios(db, cases=rag_cases, kb_id=kb.id,
                            runtime_settings=runtime, quality_config=config.get("evaluation_config", {}),
                            on_case_completed=checkpoint))
                if agent_cases:
                    scopes = await _agent_scopes(db, t, u, agent_cases, runtime)
                    chunks.append(await run_agent_scenarios(db, task_id=tid, cases=agent_cases,
                        knowledge_scopes=scopes,
                        runtime_settings=runtime, quality_config=config.get("evaluation_config", {}),
                        on_case_completed=checkpoint))
                results = [r for chunk in chunks for r in chunk["cases"]]
                quality = aggregate_scenario_quality(config["cases"], results, config=config.get("evaluation_config"),
                    independent=all(chunk["quality"].get("independent_judge") for chunk in chunks))
                summary = {"cases": results, "quality": quality, "scope": "end_to_end",
                           "gate": {"status": quality["status"], "passed": quality["status"] == "passed"}}
                runid = None
            elif t.kind == "rag" and any(c.get("turns") for c in t.config["cases"]):
                from app.evaluation.rag_scenarios import run_rag_scenarios
                from app.services.data_platform_service import validate_snapshot
                from app.retrieval.snapshot_scope import use_snapshot_versions
                from app.retrieval.applicability import use_business_date
                snap = await db.get(KnowledgeSnapshot, t.snapshot_id)
                ids = await validate_snapshot(db, snap, runtime)
                with use_snapshot_versions(ids), use_business_date(snap.business_date):
                    summary = await run_rag_scenarios(db, cases=t.config["cases"], kb_id=kb.id,
                        runtime_settings=runtime, quality_config=t.config.get("evaluation_config", {}),
                        on_case_completed=checkpoint)
                runid = None
            elif t.kind == "agent_contract":
                from app.evaluation.agent_contracts import run_agent_contracts

                summary = await run_agent_contracts(
                    db, task_id=tid, runtime_settings=runtime, on_case_completed=checkpoint,
                    frozen_cases=t.config["cases"]
                )
                summary["gate"] = {
                    "passed": all(c.get("status") == "passed" for c in summary["cases"])
                }
                runid = None
            else:
                from app.services.data_platform_service import validate_snapshot
                from app.retrieval.snapshot_scope import use_snapshot_versions
                from app.services.eval_service import run_eval

                snap = await db.get(KnowledgeSnapshot, t.snapshot_id)
                if not snap:
                    raise RuntimeError("input_unavailable")
                ids = await validate_snapshot(db, snap, runtime)
                qs = [
                    SimpleNamespace(
                        id=uuid.uuid5(tid, str(i)),
                        knowledge_base_id=kb.id,
                        case_id=c.get("case_id", str(i)),
                        question_type=c.get("question_type", "text"),
                        expected_doc_id=None,
                        expected_chunk_ids=None,
                        evidence_anchors=c.get("evidence_anchors"),
                        expected_answer=c.get("expected_answer"),
                        scoring_rubric=c.get("scoring_rubric"),
                        question=c["question"],
                        history=c.get("history", []), memories=c.get("memories", []),
                        split=c.get("split"), tags=c.get("tags", []),
                        case_category=c.get("case_category", "positive"),
                        source_kind=c.get("source_kind", "synthetic"),
                    )
                    for i, c in enumerate(t.config["cases"])
                ]
                from app.models.eval import EvalRun

                baseline = await db.get(EvalRun, t.baseline_run_id) if t.baseline_run_id else None
                if baseline:
                    served = baseline.config.get("served_versions") or []
                    expected = {str(v["version_id"]) for v in snap.manifest["versions"]}
                    actual = {str(v["version_id"]) for v in served}
                    knowledge_hash = sha256([
                        {"document_id": item["document_id"], "text": item.get("text_sha256") or f"version:{item['version_id']}"}
                        for item in sorted(snap.manifest["versions"], key=lambda row: row["document_id"])
                    ])
                    previous_hash = (baseline.config or {}).get("served_versions_sha256")
                    knowledge_changed = previous_hash != knowledge_hash if previous_hash else expected != actual
                    if (
                        scoring_manifest(baseline.prompt_manifest) != scoring_manifest(prompt_manifest())
                        or baseline.dataset_hash != t.config["dataset_hash"]
                        or baseline.judge_model != (judge or {}).get("llm_model")
                        or baseline.judge_provider != (judge or {}).get("llm_provider")
                    ):
                        raise RuntimeError("baseline_incompatible_provenance")
                baseline_options = (
                    {"baseline_selection": "explicit", "baseline_metrics": baseline.metrics}
                    if baseline
                    else {"baseline_selection": "none"}
                )
                with use_snapshot_versions(ids):
                    run = await run_eval(
                        db,
                        kb.id,
                        question_set=qs,
                        business_date=snap.business_date,
                        run_generation=t.config["run_generation"],
                        strict_judge=False,
                        quality_config=t.config.get("evaluation_config", {}),
                        platform_task_id=tid,
                        runtime_settings_override=runtime,
                        on_case_completed=checkpoint,
                        dataset_identity_override={
                            "dataset_hash": t.config["dataset_hash"],
                            "dataset_version": str(t.dataset_version_id),
                            "suite_name": "platform",
                        },
                        knowledge_changed_override=bool(baseline and knowledge_changed),
                        **baseline_options,
                    )
                await validate_snapshot(db, snap, runtime)
                summary = {
                    "metrics": run.metrics,
                    "gate": run.gate,
                    "quality": (run.detail or {}).get("quality"),
                    "comparison": run.comparison,
                    "scoring_coverage": (run.detail or {}).get("scoring_coverage"),
                    "metric_coverage": {key: {
                        "scored": sum(isinstance(c.get(key), (int, float)) for c in (run.detail or {}).get("questions", [])),
                        "total": len(t.config["cases"])}
                        for key in ("recall_at_k", "hit_at_k", "mrr", "ndcg_at_k")},
                    "provenance": {
                        "config": run.config,
                        "candidate_provider": run.candidate_provider,
                        "candidate_model": run.candidate_model,
                        "judge_provider": run.judge_provider,
                        "judge_model": run.judge_model,
                        "prompt_manifest": run.prompt_manifest,
                        "dataset_hash": run.dataset_hash,
                        "release_image_digest": t.config.get('release_image_digest', ''),
                        "release_source_tree_sha256": t.config.get('release_source_tree_sha256', ''),
                    },
                }

                runid = run.id
            await guard()
            current = await db.get(EvaluationTask, tid, populate_existing=True)
            from app.evaluation.performance import summarize_performance
            performance = summarize_performance(current.results)
            summary = {**summary, "performance": performance,
                       "metrics": {**summary.get("metrics", {}), **performance["metrics"]}}
            summary = {**current.summary, **summary}
            await db.execute(
                update(EvaluationTask)
                .where(
                    EvaluationTask.id == tid,
                    EvaluationTask.execution_token == token,
                    EvaluationTask.status == "running",
                )
                .values(status="completed", summary=summary, eval_run_id=runid, finished_at=now())
            )
            await db.commit()
    except asyncio.CancelledError:
        # 部署等待到期才中断；保留已写入检查点与费用，不将付费任务重新排队。
        async with SessionLocal() as db:
            row = await db.get(EvaluationTask, tid, with_for_update=True)
            if row and row.execution_token == token and row.status in ("running", "cancel_requested"):
                row.status = "cancelled" if row.status == "cancel_requested" else "interrupted"
                row.error = "worker_interrupted"
                row.finished_at = now()
                row.execution_token += 1
                await db.commit()
        raise
    except Exception as exc:
        async with SessionLocal() as db:
            row = await db.get(EvaluationTask, tid, with_for_update=True)
            if row.execution_token == token and row.status in ("running", "cancel_requested"):
                row.status = ("cancelled" if row.status == "cancel_requested"
                              else "input_unavailable" if str(exc) == "input_unavailable"
                              else "failed")
                row.error = dispatch_error_code(exc)
                from app.evaluation.eligibility import AcceptanceConflict
                if isinstance(exc, AcceptanceConflict):
                    row.summary = {**row.summary, "conflicts": exc.detail["conflicts"]}
                row.finished_at = now()
                from app.evaluation.quality import aggregate_quality
                partial = getattr(exc, "eval_partial_details", None) or getattr(exc, "details", None) or []
                if partial:
                    indexed = {r.get("case_id"): r for r in [*row.results, *partial] if isinstance(r, dict) and r.get("case_id")}
                    row.results = list(indexed.values())
                row.summary = {**row.summary, "quality": aggregate_quality(
                    row.config.get("cases", []), row.results,
                    config=row.config.get("evaluation_config"), default_kind=row.kind, independent=False)}
                await db.commit()
    finally:
        heart.cancel()
        if attribution:
            reset_cost_attribution(attribution)
        active_task.reset(active)
        if experiment_id:
            async with SessionLocal() as db:
                await sync_experiment(db, experiment_id)
                await db.commit()


async def startup(ctx):
    if settings.git_sha and settings.git_sha != "unknown":
        async with SessionLocal() as db:
            policies = list(
                await db.scalars(select(RegressionPolicy).where(RegressionPolicy.enabled.is_(True)))
            )
            for kb_id in {p.knowledge_base_id for p in policies}:
                prior = await db.scalar(
                    select(EvaluationEvent).where(
                        EvaluationEvent.knowledge_base_id == kb_id,
                        EvaluationEvent.event_type == "deployment",
                        EvaluationEvent.identity == settings.git_sha,
                    )
                )
                if not prior:
                    db.add(
                        EvaluationEvent(
                            knowledge_base_id=kb_id,
                            event_type="deployment",
                            identity=settings.git_sha,
                            payload={},
                        )
                    )
            await db.commit()
    await dispatch(ctx)


async def process_events():
    async with SessionLocal() as db:
        events = list(
            await db.scalars(
                select(EvaluationEvent)
                .where(EvaluationEvent.processed_at.is_(None))
                .order_by(EvaluationEvent.created_at)
                .limit(50)
            )
        )
        # Rollback expires the identity map, including not-yet-dispatched events.
        event_values = [(event.id, event.knowledge_base_id, event.event_type, dict(event.payload))
                        for event in events]
        for event_id, event_kb, event_type, event_payload in event_values:
            errors = {}
            policies = list(
                await db.scalars(
                    select(RegressionPolicy).where(
                        RegressionPolicy.knowledge_base_id == event_kb,
                        RegressionPolicy.enabled.is_(True),
                    )
                )
            )
            policy_values = [
                {
                    key: getattr(p, key)
                    for key in (
                        "id",
                        "snapshot_id",
                        "created_by_id",
                        "version_id",
                        "max_cost_usd",
                        "run_generation",
                        "baseline_run_id",
                        "triggers",
                    )
                }
                for p in policies
            ]
            for values in policy_values:
                p = SimpleNamespace(**values)
                trigger = "knowledge" if event_type.startswith("knowledge") else event_type
                if trigger not in p.triggers:
                    continue
                try:
                    sid = p.snapshot_id
                    if trigger == "knowledge":
                        frozen = event_payload.get("snapshots", {}).get(str(p.id))
                        if not frozen:
                            raise RuntimeError("event_snapshot_unavailable")
                        sid = uuid.UUID(frozen)
                    user = await db.get(User, p.created_by_id)
                    if trigger == "configuration":
                        frozen = event_payload.get("runtimes", {}).get(str(p.id))
                        kb = await db.get(KnowledgeBase, event_kb)
                        if (
                            frozen is None
                            or public_runtime(await runtime_for(db, kb, user)) != frozen
                        ):
                            raise RuntimeError("event_configuration_superseded")
                    await submit_task(
                        db,
                        user,
                        TaskInput(
                            dataset_version_id=p.version_id,
                            snapshot_id=sid,
                            max_cost_usd=float(p.max_cost_usd),
                            run_generation=p.run_generation,
                            baseline_run_id=p.baseline_run_id,
                        ),
                        f"policy:{p.id}:event:{event_id}",
                    )
                except Exception as exc:
                    await db.rollback()
                    errors[str(p.id)] = dispatch_error_code(exc)
            current = await db.get(EvaluationEvent, event_id)
            current.payload = {**current.payload, "dispatch_errors": errors}
            current.processed_at = now()
            await db.commit()


async def dispatch(ctx):
    await process_events()
    from app.services.evaluation_operations_service import process_sampling_policies
    await process_sampling_policies()
    async with SessionLocal() as db:
        stale = list(
            await db.scalars(
                select(EvaluationTask)
                .where(
                    EvaluationTask.status.in_(["running", "cancel_requested"]),
                    EvaluationTask.heartbeat_at < now() - timedelta(minutes=2),
                )
                .with_for_update()
            )
        )
        for t in stale:
            t.status = "interrupted"
            t.execution_token += 1
            t.finished_at = now()
        from app.services.evaluation_experiment_service import sync_experiment
        for experiment_id in sorted({t.experiment_id for t in stale if t.experiment_id}):
            await sync_experiment(db, experiment_id)
        # Invalidate every execution token before per-fixture cleanup commits.
        await db.commit()
        for t in stale:
            await _cleanup_interrupted_agent(db, t)
        queued = list(
            await db.scalars(
                select(EvaluationTask).where(EvaluationTask.status == "queued").limit(100)
            )
        )
        for t in queued:
            await ctx["redis"].enqueue_job(
                "run_evaluation", str(t.id), _job_id=f"eval:{t.id}", _queue_name="evaluation"
            )


class WorkerSettings:
    functions = [run_evaluation, dispatch]
    cron_jobs = [cron(dispatch, second={0, 15, 30, 45})]
    on_startup = startup
    queue_name = "evaluation"
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 1
    max_tries = 1
    job_timeout = 3600
    # SIGTERM 立即停止领取，最多等待任务上限加收尾余量；Docker 另留清理时间。
    job_completion_wait = 3660
    retry_jobs = False
    health_check_interval = 5
    health_check_key = "evaluation:health-check"


async def task_reserve(reservation):
    """调用预留前锁定任务，校验执行令牌及已结算加未决费用，拒绝超额新调用。"""
    active = active_task.get()
    if not active:
        return
    await guard()
    async with SessionLocal() as db:
        t = await db.get(EvaluationTask, active[0], with_for_update=True)
        if t.execution_token != active[1] or t.status != "running":
            raise RuntimeError("evaluation_execution_revoked")
        entries = dict(t.summary.get("budget_entries", {}))
        key = str(reservation.entry_id)
        if key in entries:
            return
        amount = reservation.reserved_cost
        if t.spent_cost_usd + t.reserved_cost_usd + amount > t.max_cost_usd:
            from app.evaluation.errors import EvaluationBudgetExceededError
            raise EvaluationBudgetExceededError("evaluation_budget_exceeded", limit=t.max_cost_usd,
                spent=t.spent_cost_usd, reserved=t.reserved_cost_usd, requested=amount)
        from app.services.evaluation_experiment_service import reserve_domain
        await reserve_domain(db, t, reservation)
        entries[key] = {"reserved": str(amount), "settled": False}
        t.summary = {**t.summary, "budget_entries": entries}
        t.reserved_cost_usd += amount
        await db.commit()


async def task_settle(reservation, actual):
    """按预留条目幂等结算；未知费用保留预留，不能伪造为零费用。"""
    active = active_task.get()
    if not active:
        return
    from decimal import Decimal

    async with SessionLocal() as db:
        t = await db.get(EvaluationTask, active[0], with_for_update=True)
        entries = dict(t.summary.get("budget_entries", {}))
        key = str(reservation.entry_id)
        entry = entries.get(key)
        if not entry or entry["settled"]:
            return
        if actual is None:
            return  # Unknown settlement retains its reservation and never becomes a measured cost.
        entry = {**entry, "settled": True}
        entries[key] = entry
        amount = Decimal(entry["reserved"])
        from app.services.evaluation_experiment_service import settle_domain
        await settle_domain(db, t, reservation, actual)
        t.reserved_cost_usd = max(Decimal(0), t.reserved_cost_usd - amount)
        t.spent_cost_usd += Decimal(str(actual)) if actual is not None else amount
        t.summary = {**t.summary, "budget_entries": entries}
        await db.commit()
