"""冻结实验、累计预算与成对结果；启动在一个事务内创建全部任务。"""
from copy import deepcopy
from decimal import Decimal
import uuid

from sqlalchemy import select
from app.evaluation.provenance import sha256
from app.evaluation.runtime import resolve_variant
from app.models.evaluation_platform import (
    EvalDataset, EvalDatasetVersion, EvaluationBudgetDomain, EvaluationBudgetEntry,
    EvaluationExperiment, EvaluationPromptRevision, EvaluationTask,
)
from app.models.model_cost import ModelCostEntry
from app.schemas.evaluation_platform import TaskInput
from app.services.evaluation_operations_service import check_operations_access, validate_source_cases
from app.services.evaluation_platform_service import runtime_for, execution_identity, submit_task


async def budget_totals(db, domain):
    rows = (await db.execute(select(EvaluationBudgetEntry, ModelCostEntry).join(
        ModelCostEntry, ModelCostEntry.id == EvaluationBudgetEntry.cost_entry_id
    ).where(EvaluationBudgetEntry.budget_domain_id == domain.id))).all()
    spent = pending = development = Decimal(0)
    for entry, cost in rows:
        actual = (Decimal(cost.actual_cost) if cost.status != "reserved"
                  else entry.actual_usd)
        amount = Decimal(actual) if actual is not None else Decimal(entry.reserved_usd)
        if actual is None:
            pending += amount
        else:
            spent += amount
        if entry.phase != "acceptance":
            development += amount
    return {"spent_usd": spent, "reserved_usd": pending, "development_used_usd": development,
            "remaining_usd": max(Decimal(0), domain.cap_usd - spent - pending),
            "development_remaining_usd": max(Decimal(0), min(
                domain.cap_usd - spent - pending,
                domain.cap_usd - domain.acceptance_reserve_usd - development))}


async def reserve_domain(db, task, reservation):
    if task.config.get("purpose") == "acceptance":
        from app.evaluation.eligibility import require_isolation, validate_frozen_task
        validate_frozen_task(task)
        await require_isolation(db, task.knowledge_base_id, task.config["cases"])
    if not task.budget_domain_id:
        return
    domain = await db.get(EvaluationBudgetDomain, task.budget_domain_id, with_for_update=True)
    if not domain or domain.workspace_id != task.workspace_id:
        raise RuntimeError("budget_domain_scope_mismatch")
    existing = await db.scalar(select(EvaluationBudgetEntry).where(
        EvaluationBudgetEntry.cost_entry_id == reservation.entry_id))
    if existing:
        if existing.task_id != task.id:
            raise RuntimeError("budget_entry_identity_conflict")
        return
    totals = await budget_totals(db, domain)
    phase = task.config.get("purpose", "development")
    remaining = totals["remaining_usd" if phase == "acceptance" else "development_remaining_usd"]
    if reservation.reserved_cost > remaining:
        from app.evaluation.errors import EvaluationBudgetExceededError
        raise EvaluationBudgetExceededError("evaluation_domain_budget_exceeded", limit=domain.cap_usd,
            spent=totals["spent_usd"], reserved=totals["reserved_usd"], requested=reservation.reserved_cost)
    db.add(EvaluationBudgetEntry(budget_domain_id=domain.id, cost_entry_id=reservation.entry_id,
        task_id=task.id, phase=phase, reserved_usd=reservation.reserved_cost))


async def settle_domain(db, task, reservation, actual):
    if not task.budget_domain_id or actual is None:
        return
    await db.get(EvaluationBudgetDomain, task.budget_domain_id, with_for_update=True)
    entry = await db.scalar(select(EvaluationBudgetEntry).where(
        EvaluationBudgetEntry.cost_entry_id == reservation.entry_id))
    if entry and entry.actual_usd is None:
        entry.actual_usd = Decimal(str(actual))


async def resolve_experiment_variant(db, user, experiment, variant, *, base=None):
    kb = await check_operations_access(db, user, experiment.knowledge_base_id)
    runtime = base or await runtime_for(db, kb, user)
    prompt = None
    if variant.get("prompt_revision_id"):
        row = await db.get(EvaluationPromptRevision, uuid.UUID(variant["prompt_revision_id"]))
        if not row or row.knowledge_base_id != kb.id or row.module != experiment.definition["module"]:
            raise ValueError("experiment_prompt_scope_mismatch")
        prompt = row.content
    strip_fallback = experiment.definition.get("purpose") != "acceptance"
    return await resolve_variant(
        db,
        runtime,
        module=experiment.definition["module"],
        parameters=variant["parameters"],
        prompt=prompt,
        strip_fallback=strip_fallback,
    )


async def validate_replay_source(db, experiment, source, cases, runtime):
    if experiment.definition["mode"] != "replay":
        return
    module = experiment.definition["module"]
    ignored = ({"rerank_pool_size", "neighbor_expansion_chunks"} if module == "rerank" else
               {"max_generation_context_chunks"} if module == "generation" else set())
    if any(ignored.intersection(v["parameters"]) for v in experiment.definition["variants"]):
        raise ValueError("parameter_outside_replay_boundary")
    from app.evaluation.replay import _prepare
    from app.models.evaluation_platform import KnowledgeSnapshot
    from app.services.data_platform_service import validate_snapshot
    from app.retrieval.snapshot_scope import use_snapshot_versions
    snapshot = await db.get(KnowledgeSnapshot, experiment.snapshot_id) if experiment.snapshot_id else None
    ids = await validate_snapshot(db, snapshot, runtime) if snapshot else []
    with use_snapshot_versions(ids):
        _prepare(cases, source.results, module, [experiment.knowledge_base_id])


async def create_experiment(db, user, payload):
    kb = await check_operations_access(db, user, payload.knowledge_base_id)
    domain = await db.get(EvaluationBudgetDomain, payload.budget_domain_id)
    if not domain or domain.workspace_id != kb.workspace_id:
        raise ValueError("budget_domain_scope_mismatch")
    version = await db.get(EvalDatasetVersion, payload.dataset_version_id)
    dataset = await db.get(EvalDataset, version.dataset_id) if version else None
    if not dataset or dataset.knowledge_base_id != kb.id or version.kind == "agent_contract":
        raise ValueError("experiment_dataset_scope_mismatch")
    await validate_source_cases(db, user, version.cases, kb.id)
    from app.evaluation.eligibility import validate_execution, require_isolation
    validate_execution(version.kind, version.cases, True, purpose=payload.purpose,
                       role=(version.evaluation_config or {}).get("dataset_role"),
                       domain=domain.id, mode=payload.mode)
    if payload.purpose == "acceptance":
        await require_isolation(db, kb.id, version.cases, viewer=user)
    source = None
    if payload.mode == "replay":
        source = await db.get(EvaluationTask, payload.source_task_id)
        if (not source or source.knowledge_base_id != kb.id or source.status != "completed"
                or source.dataset_version_id != version.id
                or source.snapshot_id != (payload.snapshot_id or version.snapshot_id)
                or source.config.get("mode") == "replay"):
            raise ValueError("replay_source_incompatible")
        await validate_source_cases(db, user, source.config.get("cases", []), kb.id)
    definition = payload.model_dump(mode="json")
    definition["source_results_hash"] = sha256(source.results) if source else None
    experiment = EvaluationExperiment(knowledge_base_id=kb.id, created_by_id=user.id,
        name=payload.name, dataset_version_id=version.id,
        snapshot_id=payload.snapshot_id or version.snapshot_id,
        budget_domain_id=domain.id, definition=definition)
    base = await runtime_for(db, kb, user)
    from app.services.evaluation_platform_service import dataset_requires_snapshot
    needs_snapshot = dataset_requires_snapshot(version.kind, version.cases)
    if needs_snapshot or experiment.snapshot_id is not None:
        from app.models.evaluation_platform import KnowledgeSnapshot
        from app.services.data_platform_service import validate_snapshot
        snap = await db.get(KnowledgeSnapshot, experiment.snapshot_id) if experiment.snapshot_id else None
        if not snap or snap.knowledge_base_id != kb.id:
            raise ValueError("snapshot_required" if needs_snapshot else "snapshot_scope_mismatch")
        if needs_snapshot:
            await validate_snapshot(db, snap, base)
    if payload.purpose != "acceptance" and (base.get("llm_fallback") or base.get("llm_fallbacks") or base.get("rerank_fallbacks")):
        definition["failover_stripped"] = True
    await validate_replay_source(db, experiment, source, version.cases, base)
    definition["frozen_variants"] = {}
    for variant in definition["variants"]:
        runtime = await resolve_experiment_variant(db, user, experiment, variant, base=base)
        definition["frozen_variants"][variant["label"]] = execution_identity(runtime)
    experiment.definition = definition
    db.add(experiment)
    await db.commit()
    await db.refresh(experiment)
    return experiment


async def start_experiment(db, user, experiment_id):
    experiment = await db.get(EvaluationExperiment, experiment_id, with_for_update=True)
    if not experiment:
        raise ValueError("experiment_not_found")
    kb = await check_operations_access(db, user, experiment.knowledge_base_id)
    if experiment.status != "draft":
        return experiment  # Idempotent: no second set of chargeable tasks.
    definition = deepcopy(experiment.definition)
    base = await runtime_for(db, kb, user)
    runtimes = {}
    for variant in definition["variants"]:
        runtime = await resolve_experiment_variant(db, user, experiment, variant, base=base)
        if execution_identity(runtime) != definition["frozen_variants"][variant["label"]]:
            raise ValueError("experiment_configuration_changed")
        runtimes[variant["label"]] = runtime
    source_id = definition.get("source_task_id")
    if source_id:
        source = await db.get(EvaluationTask, uuid.UUID(source_id))
        if not source or sha256(source.results) != definition["source_results_hash"]:
            raise ValueError("replay_source_changed")
        await validate_source_cases(db, user, source.config.get("cases", []), kb.id)
        version = await db.get(EvalDatasetVersion, experiment.dataset_version_id)
        await validate_replay_source(db, experiment, source, version.cases, base)
    ids = []
    # A/B alternating order across repeats reduces fixed order bias.
    for repeat in range(definition["repeats"]):
        variants = definition["variants"][::1 if repeat % 2 == 0 else -1]
        for variant in variants:
            label = variant["label"]
            task = await submit_task(db, user, TaskInput(
                dataset_version_id=experiment.dataset_version_id, snapshot_id=experiment.snapshot_id,
                budget_domain_id=experiment.budget_domain_id, max_cost_usd=definition["max_cost_usd"],
                purpose=definition["purpose"], run_generation=True,
            ), f"experiment:{experiment.id}:{label}:{repeat}", commit=False,
                runtime_override=runtimes[label], experiment_id=experiment.id,
                extra_config={"variant": label, "repeat": repeat, "mode": definition["mode"],
                              "module": definition["module"], "source_task_id": source_id,
                              "candidate_identity": sha256(definition["frozen_variants"][label])})
            ids.append(str(task.id))
    experiment.definition = {**definition, "task_ids": ids}
    experiment.status = "running"
    await db.commit()
    await db.refresh(experiment)
    return experiment


def experiment_status(experiment, tasks):
    if experiment.status == "draft" and not tasks:
        return "draft"
    expected = {(i, side) for i in range(experiment.definition["repeats"]) for side in ("A", "B")}
    actual = {(t.repeat, t.variant) for t in tasks}
    if actual != expected or len(tasks) != len(expected):
        return "missing_tasks"
    states = {t.status for t in tasks}
    if states & {"queued", "running", "cancel_requested"}:
        return "running"
    if states == {"completed"}:
        return "completed"
    return "cancelled" if states == {"cancelled"} else "incomplete"


async def experiment_states(db, experiments):
    grouped = {e.id: [] for e in experiments}
    if grouped:
        for row in await db.execute(select(EvaluationTask.experiment_id, EvaluationTask.status,
                EvaluationTask.config["repeat"].as_integer().label("repeat"),
                EvaluationTask.config["variant"].as_string().label("variant"),
                ).where(EvaluationTask.experiment_id.in_(grouped))):
            grouped[row.experiment_id].append(row)
    return {e.id: experiment_status(e, grouped[e.id]) for e in experiments}


async def sync_experiment(db, experiment_id):
    if not experiment_id:
        return
    experiment = await db.get(EvaluationExperiment, experiment_id, with_for_update=True,
                              populate_existing=True)
    if experiment:
        experiment.status = (await experiment_states(db, [experiment]))[experiment.id]


async def compare_experiment(db, user, experiment):
    await check_operations_access(db, user, experiment.knowledge_base_id)
    tasks = list(await db.scalars(select(EvaluationTask).where(
        EvaluationTask.experiment_id == experiment.id).order_by(EvaluationTask.created_at)))
    for task in tasks:
        await validate_source_cases(db, user, task.config.get("cases", []), task.knowledge_base_id)
    paired = []
    for repeat in range(experiment.definition["repeats"]):
        sides = {t.config["variant"]: t for t in tasks if t.config.get("repeat") == repeat}
        a, b = sides.get("A"), sides.get("B")
        if not a or not b:
            continue
        ar, br = ({str(c.get("case_id")): c for c in t.results} for t in (a, b))
        for case in a.config["cases"]:
            cid = str(case["case_id"])
            aq, bq = ar.get(cid, {}).get("quality", {}), br.get(cid, {}).get("quality", {})
            paired.append({"repeat": repeat, "case_id": cid, "A": aq, "B": bq,
                           "score_delta": bq["score"] - aq["score"] if isinstance(aq.get("score"), (int, float))
                           and isinstance(bq.get("score"), (int, float)) else None})
    return {"experiment_id": str(experiment.id), "status": (await experiment_states(db, [experiment]))[experiment.id],
            "scope": "module_replay" if experiment.definition["mode"] == "replay" else "end_to_end",
            "tasks": [{"id": str(t.id), "variant": t.config["variant"], "repeat": t.config["repeat"],
                       "status": t.status, "summary": t.summary} for t in tasks], "paired_cases": paired}
