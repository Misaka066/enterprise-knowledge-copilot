"""后台评测的冻结输入和治理。"""

from decimal import Decimal
from sqlalchemy import select
from fastapi.encoders import jsonable_encoder
from app.models.evaluation_platform import (
    EvalDataset,
    EvalDatasetVersion,
    EvaluationTask,
    EvaluationEvent,
)
from app.models.knowledge_base import KnowledgeBase
from app.evaluation.provenance import sha256
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings
from app.services.settings_service import get_effective_settings


async def record_evaluation_event(db, kb_id, event_type, identity, payload=None):
    """在调用方业务事务中记录回归输入和触发事件。
    
    先 flush 读取事务内变更；只为已启用规则冻结快照及配置，
    不自行 commit，保证发布失败时事件也回滚。"""
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models.evaluation_platform import RegressionPolicy

    if not isinstance(db, AsyncSession):
        return
    await db.flush()
    data = dict(payload or {})
    snapshots = {}
    runtimes = {}
    policies = list(
        await db.scalars(
            select(RegressionPolicy).where(
                RegressionPolicy.knowledge_base_id == kb_id, RegressionPolicy.enabled.is_(True)
            )
        )
    )
    for policy in policies:
        trigger = "knowledge" if event_type.startswith("knowledge") else event_type
        if trigger not in policy.triggers:
            continue
        try:
            async with db.begin_nested():
                if trigger == "knowledge":
                    from app.services.data_platform_service import create_snapshot
        
                    snap = await create_snapshot(
                        db, kb_id, policy.created_by_id, name=f"自动回归 {identity}", commit=False
                    )
                    await db.flush()
                    snapshots[str(policy.id)] = str(snap.id)
                elif trigger == "configuration":
                    from app.models.user import User
        
                    kb = await db.get(KnowledgeBase, kb_id)
                    user = await db.get(User, policy.created_by_id)
                    runtime = await runtime_for(db, kb, user)
                    runtimes[str(policy.id)] = public_runtime(runtime)
        except Exception:
            # Advisory regression must not roll back a valid publication when
            # its evaluation provider/configuration cannot be captured.
            data.setdefault("capture_errors", {})[str(policy.id)] = "event_capture_failed"
    data.update(snapshots=snapshots, runtimes=runtimes)
    db.add(
        EvaluationEvent(
            knowledge_base_id=kb_id, event_type=event_type, identity=identity, payload=data
        )
    )


def public_runtime(runtime):
    def sanitize(value):
        if isinstance(value, dict):
            return {k: sanitize(v) for k, v in value.items()
                    if k.lower() not in {"token", "access_token", "refresh_token", "api_token"}
                    and not any(s in k.lower() for s in (
                        "secret", "password", "api_key", "credential", "authorization", "cookie"))}
        if isinstance(value, (list, tuple)):
            return [sanitize(v) for v in value]
        return value
    return jsonable_encoder(sanitize(runtime))


async def runtime_for(db, kb, user):
    runtime, _ = await resolve_workspace_runtime_settings(
        db, kb.workspace_id, await get_effective_settings(db)
    )
    return await evaluation_runtime(db, runtime)


async def evaluation_runtime(db, runtime):
    """Use identical offline overrides for preflight, submit and worker execution."""
    from app.services.eval_service import attach_judge_runtime
    from app.config import settings
    runtime = dict(runtime)
    # Offline runs use the real retry path even when their isolated DB runs in
    # DEBUG. Freeze the effective policy with the candidate's execution identity.
    runtime.update(
        evaluation_enforce_model_identity=True,
        evaluation_structured_reasoning_effort=settings.eval_structured_reasoning_effort,
        evaluation_provider_timeout_seconds=settings.eval_provider_timeout_seconds,
        evaluation_stream_generate=settings.eval_stream_generate,
        evaluation_enforce_exact_model_identity=(settings.llm_model in {"grok-4.5", "grok-4.7"}
                                                  and settings.eval_judge_model == "grok-4.7"),
        provider_resilience_enabled=True,
        provider_retry_attempts=settings.provider_retry_attempts,
        provider_retry_base_seconds=settings.provider_retry_base_seconds,
        provider_retry_max_seconds=settings.provider_retry_max_seconds,
        provider_retry_after_max_seconds=120.0,
        # A planner request may take 120s; retries and Retry-After belong inside
        # the offline envelope, rather than being cancelled during backoff.
        agent_planner_timeout_seconds=max(settings.agent_planner_timeout_seconds,
            settings.eval_provider_timeout_seconds * max(1, settings.provider_retry_attempts)
            + 120 * max(0, settings.provider_retry_attempts - 1)),
    )
    return await attach_judge_runtime(db, runtime)


def execution_identity(runtime, run_generation=True):
    """Both fresh execution and completed-result reuse use this same identity."""
    from app.config import settings
    from app.evaluation.provenance import prompt_manifest, tool_schema_identity
    from app.services.eval_service import _judge_runtime
    judge = _judge_runtime(runtime, strict=False) if run_generation else None
    return {"runtime": public_runtime(runtime), "judge_runtime": public_runtime(judge or {}),
            "git_sha": settings.git_sha, "prompt_manifest": prompt_manifest(),
            "tool_schema_identity": tool_schema_identity(), "release_image_digest": settings.release_image_digest,
            "release_source_tree_sha256": settings.release_source_tree_sha256}


def validate_execution_identity(task, runtime):
    current = execution_identity(runtime, task.config["run_generation"])
    if current["judge_runtime"] != task.config.get("judge_runtime", {}):
        raise RuntimeError("judge_configuration_changed")
    if any(current[key] != task.config.get(key) for key in ("git_sha", "prompt_manifest", "tool_schema_identity")):
        raise RuntimeError("execution_revision_changed")
    if current['release_image_digest'] != task.config.get('release_image_digest', ''):
        raise RuntimeError('execution_image_changed')
    if current['release_source_tree_sha256'] != task.config.get('release_source_tree_sha256', ''):
        raise RuntimeError('execution_source_tree_changed')
    if current["runtime"] != task.config["runtime"]:
        raise RuntimeError("configuration_changed")


def case_requires_snapshot(case: dict, default_kind: str = "rag") -> bool:
    if not isinstance(case, dict):
        return False
    kind = case.get("kind", default_kind)
    if kind == "rag":
        return True
    if kind == "agent":
        if case.get("knowledge_mode") == "snapshot":
            return True
        return any(
            isinstance(turn, dict) and turn.get("knowledge_mode") == "snapshot"
            for turn in (case.get("turns") or [])
        )
    return False


def dataset_requires_snapshot(kind: str, cases: list | None) -> bool:
    if kind == "rag":
        return True
    return any(case_requires_snapshot(c, kind) for c in (cases or []))


def _bind_string_anchors(anchors: list | None, expected_doc_id: str | None, chunks: list) -> list:
    from app.evaluation.anchors import normalize_anchors
    from app.evaluation.resume_dataset import normalized_quote

    bound = []
    for anchor in anchors or []:
        if isinstance(anchor, dict):
            bound.append(anchor)
            continue
        quote = normalized_quote(anchor)
        matches = {
            str(doc_id)
            for doc_id, text in chunks
            if quote in normalized_quote(text)
            and (not expected_doc_id or str(doc_id) == str(expected_doc_id))
        }
        if len(matches) != 1:
            raise ValueError("dataset_anchor_document_required")
        bound.append({"document_id": next(iter(matches)), "quote": anchor})
    return normalize_anchors(bound)


async def publish_dataset(db, dataset, snapshot_id, *, user=None):
    """校验必要标注并创建不可变题集版本；草稿修改不影响已发布版本。"""
    from app.services.data_platform_service import validate_snapshot
    from app.models.evaluation_platform import KnowledgeSnapshot

    locked = await db.get(EvalDataset, dataset.id, with_for_update=True, populate_existing=True)
    from copy import deepcopy
    from app.evaluation.quality import EvaluationConfig, normalize_case
    cases = [normalize_case(c) for c in deepcopy(locked.draft_cases)]
    profile = EvaluationConfig.model_validate(getattr(locked, "evaluation_config", None) or {}).model_dump()
    if profile["dataset_role"] == "online" and any(not c.get("source_sample_id") for c in cases):
        raise ValueError("online_dataset_requires_real_sources")
    if any(c.get("source_sample_id") for c in cases):
        if user is None:
            raise ValueError("source_publication_actor_required")
        from app.services.evaluation_operations_service import validate_source_cases
        await validate_source_cases(db, user, cases, locked.knowledge_base_id, check_annotation=True)
    if dataset.kind == "agent_contract":
        if cases:
            raise ValueError("agent_suite_is_builtin")
        from app.evaluation.agent_contracts import builtin_agent_manifest
        cases = [builtin_agent_manifest()]
    if dataset.kind != "agent_contract":
        if not cases:
            raise ValueError("dataset_empty")
        for index, case in enumerate(cases):
            case.setdefault("case_id", f"case-{index + 1}")
            if dataset.kind == "mixed" and case.get("kind") not in {"rag", "agent"}:
                raise ValueError("mixed_case_kind_required")
            if dataset.kind != "mixed" and case.get("kind", dataset.kind) != dataset.kind:
                raise ValueError("case_kind_mismatch")
        if len({c["case_id"] for c in cases}) != len(cases):
            raise ValueError("dataset_duplicate_case_id")
    agent_cases = [c for c in cases if c.get("kind", dataset.kind) == "agent"]
    rag_cases = [c for c in cases if c.get("kind", dataset.kind) == "rag"]
    if agent_cases:
        from app.evaluation.agent_scenarios import validate_agent_case
        for case in agent_cases:
            validate_agent_case(case)
    snapshot_agent_cases = [c for c in agent_cases if case_requires_snapshot(c, "agent")]
    needs_snapshot = dataset_requires_snapshot(dataset.kind, cases)
    if rag_cases:
        from app.evaluation.anchors import normalize_anchors

        if not cases:
            raise ValueError("dataset_empty")
        for index, case in enumerate(cases):
            case.setdefault("case_id", f"case-{index + 1}")
        case_ids = [c.get("case_id") for c in cases if c.get("case_id")]
        if len(case_ids) != len(set(case_ids)):
            raise ValueError("dataset_duplicate_case_id")
        for c in rag_cases:
            if not isinstance(c.get("question"), str) or not c["question"].strip() or (
                not c.get("expected_answer")
                or (c.get("question_type") != "refusal" and not c.get("evidence_anchors"))
            ):
                raise ValueError("dataset_annotation_required")
            for turn in c.get("turns", []):
                if not turn.get("expected_answer"):
                    raise ValueError("scenario_turn_annotation_required")
            c["evidence_anchors"] = normalize_anchors(c.get("evidence_anchors"))
    if snapshot_agent_cases:
        from app.evaluation.anchors import normalize_anchors

        for c in snapshot_agent_cases:
            turns = c.get("turns") or []
            if not turns:
                if c.get("question_type") != "refusal" and not c.get("evidence_anchors"):
                    raise ValueError("dataset_annotation_required")
            else:
                has_turn_anchor = any(
                    isinstance(t, dict) and (t.get("question_type") == "refusal" or t.get("evidence_anchors"))
                    for t in turns
                )
                if c.get("question_type") != "refusal" and not c.get("evidence_anchors") and not has_turn_anchor:
                    raise ValueError("dataset_annotation_required")
            if "evidence_anchors" in c:
                c["evidence_anchors"] = normalize_anchors(c.get("evidence_anchors"))
            for turn in turns:
                if isinstance(turn, dict) and "evidence_anchors" in turn:
                    turn["evidence_anchors"] = normalize_anchors(turn.get("evidence_anchors"))
    version_ids = None
    if needs_snapshot or snapshot_id is not None:
        snapshot = await db.get(KnowledgeSnapshot, snapshot_id) if snapshot_id else None
        if not snapshot or snapshot.knowledge_base_id != dataset.knowledge_base_id:
            raise ValueError("snapshot_required" if needs_snapshot else "snapshot_scope_mismatch")
        version_ids = await validate_snapshot(db, snapshot)
    if version_ids is not None:
        # File suites use plain quotes. Bind those to a unique document in
        # this snapshot so both RAG and snapshot-backed Agent engines can score gold anchors.
        anchored_cases = [*rag_cases, *snapshot_agent_cases]
        has_plain_quote = any(
            isinstance(a, str)
            for c in anchored_cases
            for a in [*(c.get("evidence_anchors") or []), *(a2 for t in (c.get("turns") or []) if isinstance(t, dict) for a2 in (t.get("evidence_anchors") or []))]
        )
        if has_plain_quote:
            from app.models.chunk import Chunk

            chunks = (await db.execute(select(Chunk.document_id, Chunk.content).where(
                Chunk.document_version_id.in_(version_ids)))).all()
            for c in anchored_cases:
                if c.get("evidence_anchors"):
                    c["evidence_anchors"] = _bind_string_anchors(c.get("evidence_anchors"), c.get("expected_doc_id"), chunks)
                for turn in c.get("turns") or []:
                    if isinstance(turn, dict) and turn.get("evidence_anchors"):
                        turn["evidence_anchors"] = _bind_string_anchors(
                            turn.get("evidence_anchors"),
                            turn.get("expected_doc_id") or c.get("expected_doc_id"),
                            chunks,
                        )
    versions = list(
        await db.scalars(
            select(EvalDatasetVersion).where(EvalDatasetVersion.dataset_id == dataset.id)
        )
    )
    version = EvalDatasetVersion(
        dataset_id=dataset.id,
        version_no=max((v.version_no for v in versions), default=0) + 1,
        cases=cases,
        dataset_hash=sha256(cases),
        snapshot_id=snapshot_id,
        kind=dataset.kind,
        evaluation_config=profile,
    )
    db.add(version)
    await db.commit()
    await db.refresh(version)
    return version


async def submit_task(db, user, payload, key, *, commit=True, runtime_override=None,
                      experiment_id=None, extra_config=None):
    """校验 owner 与 AI 消费权限后冻结后台任务输入。
    
    幂等键按知识库和发起人隔离；同键不同请求拒绝。冻结版本、快照、
    运行身份及预算后持久化排队，实际模型调用仍须执行端逐次校验。"""
    version = await db.get(EvalDatasetVersion, payload.dataset_version_id)
    if not version:
        raise ValueError("dataset_version_not_found")
    dataset = await db.get(EvalDataset, version.dataset_id)
    from app.deps import require_kb_permission, require_kb_ai_consume

    await require_kb_permission(dataset.knowledge_base_id, user, db, levels=("owner",))
    await require_kb_ai_consume(dataset.knowledge_base_id, user, db)
    kb = await db.get(KnowledgeBase, dataset.knowledge_base_id)
    from app.services.evaluation_operations_service import validate_source_cases
    await validate_source_cases(db, user, version.cases, kb.id)
    existing = await db.scalar(
        select(EvaluationTask).where(
            EvaluationTask.knowledge_base_id == kb.id,
            EvaluationTask.requested_by_id == user.id,
            EvaluationTask.idempotency_key == key,
        )
    )
    request_hash = sha256({**payload.model_dump(mode="json"), **({"experiment": extra_config} if extra_config else {})})
    if existing:
        if existing.config.get("request_hash") != request_hash:
            raise ValueError("idempotency_conflict")
        return existing
    from app.evaluation.eligibility import validate_execution, require_isolation
    cases = version.cases
    if payload.case_ids:
        wanted = set(payload.case_ids)
        cases = [c for c in cases if c.get("case_id") in wanted]
        if len(cases) != len(wanted):
            raise ValueError("unknown_selected_case")
    validate_execution(version.kind, cases, payload.run_generation, purpose=payload.purpose,
                       role=(version.evaluation_config or {}).get("dataset_role"),
                       domain=payload.budget_domain_id, selected=payload.case_ids,
                       mode=(extra_config or {}).get("mode", "end_to_end"))
    if payload.purpose == "acceptance":
        await require_isolation(db, kb.id, cases, viewer=user)
    if payload.baseline_run_id:
        from app.models.eval import EvalRun

        baseline = await db.get(EvalRun, payload.baseline_run_id)
        if not baseline or baseline.knowledge_base_id != kb.id or baseline.status != "completed":
            raise ValueError("baseline_scope_mismatch")
    runtime = runtime_override or await runtime_for(db, kb, user)
    if payload.purpose == "acceptance":
        from app.evaluation.eligibility import validate_fixed_route
        validate_fixed_route(runtime)
    from app.models.acceptance_budget import WorkspaceAcceptanceBudget
    cap = await db.get(WorkspaceAcceptanceBudget, kb.workspace_id)
    acceptance_mode = cap is not None and cap.purpose == 'quality'
    if acceptance_mode:
        from app.services.acceptance_runtime_service import validate_acceptance_runtime
        await validate_acceptance_runtime(db, kb, user, runtime)
    sid = payload.snapshot_id or version.snapshot_id
    needs_snapshot = dataset_requires_snapshot(version.kind, cases)
    if needs_snapshot or sid is not None:
        from app.models.evaluation_platform import KnowledgeSnapshot
        from app.services.data_platform_service import validate_snapshot

        snap = await db.get(KnowledgeSnapshot, sid) if sid else None
        if not snap or snap.knowledge_base_id != kb.id:
            raise ValueError("snapshot_required" if needs_snapshot else "snapshot_scope_mismatch")
        if needs_snapshot:
            await validate_snapshot(db, snap, runtime)
            if runtime.get("enable_graphrag"):
                raise ValueError("snapshot_graphrag_unsupported")
    from app.evaluation.provenance import prompt_manifest, tool_schema_identity
    from app.config import settings
    from app.services.eval_service import _judge_runtime

    judge = _judge_runtime(runtime, strict=False) if payload.run_generation else None

    if payload.budget_domain_id:
        from app.models.evaluation_platform import EvaluationBudgetDomain
        domain = await db.get(EvaluationBudgetDomain, payload.budget_domain_id)
        if not domain or domain.workspace_id != kb.workspace_id:
            raise ValueError("budget_domain_scope_mismatch")

    task = EvaluationTask(
        knowledge_base_id=kb.id,
        workspace_id=kb.workspace_id,
        requested_by_id=user.id,
        dataset_version_id=version.id,
        snapshot_id=sid,
        kind=version.kind,
        max_cost_usd=Decimal(str(payload.max_cost_usd)),
        idempotency_key=key,
        baseline_run_id=payload.baseline_run_id,
        budget_domain_id=payload.budget_domain_id,
        experiment_id=experiment_id,
        config={
            "runtime": public_runtime(runtime),
            "request_hash": request_hash,
            "judge_runtime": public_runtime(judge or {}),
            "prompt_manifest": prompt_manifest(),
            "tool_schema_identity": tool_schema_identity(),
            "git_sha": settings.git_sha,
            "release_image_digest": settings.release_image_digest,
            "release_source_tree_sha256": settings.release_source_tree_sha256,
            "run_generation": payload.run_generation,
            **({"acceptance_mode": True} if acceptance_mode else {}),
            "cases": cases,
            "dataset_hash": version.dataset_hash,
            "evaluation_config": getattr(version, "evaluation_config", None) or {},
            "purpose": payload.purpose,
            "selected_case_ids": payload.case_ids,
            **(extra_config or {}),
        },
    )
    db.add(task)
    if not commit:
        await db.flush()
        return task
    from sqlalchemy.exc import IntegrityError

    scope_id = kb.id
    owner_id = user.id
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(
            select(EvaluationTask).where(
                EvaluationTask.knowledge_base_id == scope_id,
                EvaluationTask.requested_by_id == owner_id,
                EvaluationTask.idempotency_key == key,
            )
        )
        if existing and existing.config.get("request_hash") == request_hash:
            return existing
        raise ValueError("idempotency_conflict")
    await db.refresh(task)
    return task
