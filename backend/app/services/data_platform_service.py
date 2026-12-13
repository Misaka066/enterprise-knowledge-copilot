"""知识快照和工作区数据治理聚合。权限在 API 入口校验。"""
import math
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, case as sql_case, func, select, or_, exists
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.evaluation.provenance import sha256
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.evaluation_platform import (
    EvalDataset,
    EvalDatasetVersion,
    EvaluationIssue,
    EvaluationSample,
    EvaluationSamplingPolicy,
    EvaluationTask,
    KnowledgeSnapshot,
)
from app.models.eval import EvalQuestion
from app.models.feedback import FeedbackCase
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.workspace import Workspace
from app.retrieval.applicability import applicable_condition, business_today, possible_conflicts
from app.services.applicability_service import describe_documents, served_conflicts
from app.schemas.document import DocumentApplicabilityOut, DocumentConflictOut
from app.services.settings_service import get_effective_settings


def embedding_identity(runtime: dict) -> dict:
    identity = {key: runtime.get(key, getattr(settings, key, None)) for key in (
        "embedding_provider", "embedding_model", "embedding_dim", "embedding_connection_id"
    )}
    identity["endpoint_hash"] = sha256(str(runtime.get("embedding_base_url", settings.embedding_base_url) or ""))
    return identity


async def create_snapshot(db: AsyncSession, kb_id: uuid.UUID, actor_id: uuid.UUID,
                          name: str = "", business_date: date | None = None,
                          commit: bool = True) -> KnowledgeSnapshot:
    """固定指定业务日的现行版本集合及文本、索引身份。
    
    调用方先校验 owner 权限；单条查询读取完整服务集合，不复制原文件。
    commit=False 时由业务变更事务一并提交，避免事件与快照分离。"""
    day = business_date or business_today()
    # One statement observes the complete served set and its index metadata.
    rows = (await db.execute(select(Document, DocumentVersion).join(
        DocumentVersion, DocumentVersion.id == Document.current_version_id
    ).where(Document.knowledge_base_id == kb_id, applicable_condition(day)).order_by(Document.id))).all()
    runtime = await get_effective_settings(db)
    versions = []
    for document, version in rows:
        versions.append({
            "document_id": str(document.id), "version_id": str(version.id),
            "version_no": version.version_no, "text_sha256": version.normalized_text_hash,
            "file_hash": version.file_hash,
            "effective_from": str(document.effective_from) if document.effective_from else None,
            "effective_until": str(document.effective_until) if document.effective_until else None,
            "supersedes_document_id": str(document.supersedes_document_id) if document.supersedes_document_id else None,
            "embedding_identity": (version.parse_metadata or {}).get("embedding_identity"),
            "quality_policy": ((version.parse_metadata or {}).get("quality_report") or {}).get("policy_version"),
            "redaction": (version.parse_metadata or {}).get("redaction"),
        })
    manifest = {"versions": versions, "business_date": day.isoformat(),
                "embedding_identity": embedding_identity(runtime)}
    snapshot = KnowledgeSnapshot(knowledge_base_id=kb_id, created_by_id=actor_id,
        name=name.strip() or f"知识快照 {day.isoformat()}", business_date=day,
        manifest=manifest, content_hash=sha256(manifest), status="available")
    db.add(snapshot)
    await db.flush()
    if commit:
        await db.commit()
        await db.refresh(snapshot)
    return snapshot


SNAPSHOT_REASON_CODES = {
    "snapshot_source_deleted": "部分来源文档或版本已删除",
    "snapshot_content_drifted": "来源文档内容或文件哈希已变化",
    "snapshot_version_unindexed": "部分文档版本尚未完成索引",
    "snapshot_chunks_missing": "部分文档版本的检索片段已缺失",
    "snapshot_integrity_error": "快照清单完整性校验失败",
    "input_unavailable": "快照来源已不可用",
}


async def diagnose_snapshot(db: AsyncSession, snapshot: KnowledgeSnapshot) -> tuple[str, str | None]:
    """Read-only availability diagnosis for a snapshot without mutating the DB row."""
    manifest = snapshot.manifest
    if sha256(manifest) != snapshot.content_hash:
        return "unavailable", "snapshot_integrity_error"
    ids = [uuid.UUID(item["version_id"]) for item in manifest.get("versions") or []]
    if not ids:
        return ("available", None) if snapshot.status == "available" else ("unavailable", "input_unavailable")
    rows = list(await db.scalars(select(DocumentVersion).join(Document).where(
        DocumentVersion.id.in_(ids), Document.knowledge_base_id == snapshot.knowledge_base_id)))
    if len(rows) != len(ids):
        return "unavailable", "snapshot_source_deleted"
    expected = {item["version_id"]: item for item in manifest["versions"]}
    for row in rows:
        item = expected[str(row.id)]
        if row.normalized_text_hash != item["text_sha256"] or row.file_hash != item["file_hash"]:
            return "unavailable", "snapshot_content_drifted"
        if row.index_status != "indexed":
            return "unavailable", "snapshot_version_unindexed"
    present = set(await db.scalars(select(Chunk.document_version_id).where(
        Chunk.document_version_id.in_(ids)).distinct()))
    if set(ids) != present:
        return "unavailable", "snapshot_chunks_missing"
    if snapshot.status != "available":
        return "unavailable", "input_unavailable"
    return "available", None


async def validate_snapshot(db: AsyncSession, snapshot: KnowledgeSnapshot,
                            runtime_settings: dict | None = None) -> list[uuid.UUID]:
    """校验不可变清单、来源内容和可选运行身份，返回严格允许的版本 ID。
    
    不回填历史身份；来源删除、索引缺失或内容漂移均视为输入失效，
    不作为质量下降。提供运行配置时还拒绝 GraphRAG 和不同向量空间。"""
    if snapshot.status != "available":
        raise ValueError("input_unavailable")
    manifest = snapshot.manifest
    if sha256(manifest) != snapshot.content_hash:
        raise ValueError("snapshot_integrity_error")
    ids = [uuid.UUID(item["version_id"]) for item in manifest["versions"]]
    rows = list(await db.scalars(select(DocumentVersion).join(Document).where(
        DocumentVersion.id.in_(ids), Document.knowledge_base_id == snapshot.knowledge_base_id)))
    if len(rows) != len(ids):
        raise ValueError("input_unavailable")
    expected = {item["version_id"]: item for item in manifest["versions"]}
    for row in rows:
        item = expected[str(row.id)]
        if row.normalized_text_hash != item["text_sha256"] or row.file_hash != item["file_hash"]:
            raise ValueError("input_unavailable")
        if row.index_status != "indexed":
            raise ValueError("input_unavailable")
    # Content must still exist, including when a deletion races a task.
    present = set(await db.scalars(select(Chunk.document_version_id).where(
        Chunk.document_version_id.in_(ids)).distinct()))
    if set(ids) != present:
        raise ValueError("input_unavailable")
    if runtime_settings is not None:
        if runtime_settings.get("enable_graphrag"):
            raise ValueError("snapshot_graphrag_unsupported")
        if not manifest["embedding_identity"].get("endpoint_hash") or any(
            not (item.get("embedding_identity") or {}).get("endpoint_hash")
            for item in manifest["versions"]
        ):
            raise ValueError("embedding_identity_unverified")
        identity = embedding_identity(runtime_settings)
        if identity != manifest["embedding_identity"]:
            raise ValueError("embedding_identity_mismatch")
        for item in manifest["versions"]:
            if item.get("embedding_identity") is None:
                raise ValueError("embedding_identity_unverified")
            if item["embedding_identity"] != identity:
                raise ValueError("embedding_identity_mismatch")
    return ids


def scoped_kbs(allowed: list[uuid.UUID] | None, workspace_id: uuid.UUID | None = None,
               knowledge_base_id: uuid.UUID | None = None):
    """组合授权知识库与工作区过滤条件，不扩大调用方已有权限。"""
    stmt = select(KnowledgeBase.id).join(Workspace).where(Workspace.workspace_type != "evaluation")
    if allowed is not None:
        stmt = stmt.where(KnowledgeBase.id.in_(allowed))
    if workspace_id:
        stmt = stmt.where(KnowledgeBase.workspace_id == workspace_id)
    if knowledge_base_id:
        stmt = stmt.where(KnowledgeBase.id == knowledge_base_id)
    return stmt


async def _latest_eval_case_counts(
    db: AsyncSession, kb_ids: set[uuid.UUID], wanted_doc_ids: set[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Count distinct eval cases per document across legacy questions and latest dataset versions only."""
    if not kb_ids or not wanted_doc_ids:
        return {}
    wanted = {str(doc_id): doc_id for doc_id in wanted_doc_ids}
    seen_per_doc: dict[uuid.UUID, set[str]] = {}

    def _record(doc_id: uuid.UUID, case_key: str) -> None:
        seen_per_doc.setdefault(doc_id, set()).add(case_key)

    legacy_cases = (await db.execute(
        select(EvalQuestion.id, EvalQuestion.case_id, EvalQuestion.expected_doc_id, EvalQuestion.evidence_anchors)
        .where(EvalQuestion.knowledge_base_id.in_(kb_ids))
    )).all()
    for q_id, q_case_id, doc_id, anchors in legacy_cases:
        key = str(q_case_id or q_id)
        linked = {str(doc_id)} if doc_id else set()
        linked.update(str(a.get("document_id")) for a in anchors or [] if isinstance(a, dict) and a.get("document_id"))
        for linked_id in linked & wanted.keys():
            _record(wanted[linked_id], f"case:{key}")

    # Only count the latest published version per EvalDataset so publishing v2/v3 never inflates counts.
    latest_ver_subq = (
        select(
            EvalDatasetVersion.dataset_id,
            func.max(EvalDatasetVersion.version_no).label("max_ver"),
        )
        .join(EvalDataset, EvalDataset.id == EvalDatasetVersion.dataset_id)
        .where(EvalDataset.knowledge_base_id.in_(kb_ids))
        .group_by(EvalDatasetVersion.dataset_id)
        .subquery()
    )
    frozen_rows = (await db.execute(
        select(EvalDatasetVersion.dataset_id, EvalDatasetVersion.cases)
        .join(
            latest_ver_subq,
            (EvalDatasetVersion.dataset_id == latest_ver_subq.c.dataset_id)
            & (EvalDatasetVersion.version_no == latest_ver_subq.c.max_ver),
        )
    )).all()
    for dataset_id, cases in frozen_rows:
        for index, case in enumerate(cases or []):
            if not isinstance(case, dict):
                continue
            key = str(case.get("case_id") or f"{dataset_id}:{index}")
            linked = {str(case.get("expected_doc_id"))} if case.get("expected_doc_id") else set()
            linked.update(
                str(a.get("document_id"))
                for a in case.get("evidence_anchors") or []
                if isinstance(a, dict) and a.get("document_id")
            )
            for linked_id in linked & wanted.keys():
                _record(wanted[linked_id], f"case:{key}")

    return {doc_id: len(keys) for doc_id, keys in seen_per_doc.items()}


async def list_assets(
    db: AsyncSession,
    scope,
    q: str = "",
    limit: int = 100,
    offset: int = 0,
    governance_only: bool = False,
    facet: str = "all",
) -> list[dict]:
    day = business_today()
    stmt = select(Document, KnowledgeBase.name).join(KnowledgeBase).where(Document.knowledge_base_id.in_(scope))
    latest_version = aliased(DocumentVersion)
    latest_id = (select(DocumentVersion.id).where(DocumentVersion.document_id == Document.id)
        .order_by(DocumentVersion.version_no.desc()).limit(1).correlate(Document).scalar_subquery())

    conflict_ids: list[uuid.UUID] | None = None

    async def _get_conflict_ids() -> list[uuid.UUID]:
        nonlocal conflict_ids
        if conflict_ids is None:
            candidates = (await db.execute(select(Document.id, Document.knowledge_base_id, Document.filename)
                .where(Document.knowledge_base_id.in_(scope), Document.current_version_id.isnot(None),
                       applicable_condition(day)))).all()
            conflict_ids = list(possible_conflicts(list(candidates)))
        return conflict_ids

    pending = exists(select(DocumentVersion.id).where(
        DocumentVersion.document_id == Document.id, DocumentVersion.publish_status == "pending"))
    if facet == "publication":
        stmt = stmt.where(pending)
    if facet == "non_applicable":
        # SQL mirror of the overview's expired/not-yet-effective/superseded statuses.
        stmt = stmt.where(~applicable_condition(day))
    if governance_only or facet == "candidate":
        c_ids = await _get_conflict_ids()
        stmt = stmt.outerjoin(latest_version, latest_version.id == latest_id)
        governance_cond = or_(
            Document.status == "failed",
            Document.id.in_(c_ids),
            latest_version.quality_status.in_(["degraded", "failed"]),
            latest_version.review_status == "pending",
            pending,
            latest_version.index_status == "failed",
            latest_version.duplicate_of_version_id.isnot(None),
        )
        if governance_only:
            stmt = stmt.where(governance_cond)
        if facet == "candidate":
            stmt = stmt.where(
                or_(
                    governance_cond,
                    and_(
                        latest_version.id.isnot(None),
                        or_(
                            Document.current_version_id.is_(None),
                            latest_version.id != Document.current_version_id,
                        ),
                    ),
                )
            )
    if facet == "feedback":
        stmt = stmt.where(
            exists(select(FeedbackCase.id).where(FeedbackCase.linked_document_id == Document.id))
        )
    if facet == "eval":
        # Scope to documents referenced by at least one eval question or latest dataset version.
        kb_rows = list(await db.scalars(scope))
        scoped_doc_ids = set(await db.scalars(select(Document.id).where(Document.knowledge_base_id.in_(scope))))
        eval_counts_all = await _latest_eval_case_counts(db, set(kb_rows), scoped_doc_ids)
        eval_doc_ids = [doc_id for doc_id, cnt in eval_counts_all.items() if cnt > 0]
        if not eval_doc_ids:
            return []
        stmt = stmt.where(Document.id.in_(eval_doc_ids))
    if q.strip():
        stmt = stmt.where(Document.filename.ilike(f"%{q.strip()}%"))
    rows = (await db.execute(stmt.order_by(Document.updated_at.desc(), Document.id).limit(limit).offset(offset))).all()
    documents = [row[0] for row in rows]
    if not documents:
        return []
    described = await describe_documents(db, documents, today=day)
    conflicts = await served_conflicts(db, documents, today=day)
    for d in documents:
        a = described[d.id]
        d.__dict__["applicability"] = DocumentApplicabilityOut(
            status=a.status, effective_from=a.effective_from, effective_until=a.effective_until,
            superseded_by_document_id=a.superseded_by_document_id, note=a.note,
            possible_conflicts=[DocumentConflictOut(document_id=i, filename=n) for i, n in conflicts.get(d.id, [])])
    version_rows = list(await db.scalars(select(DocumentVersion).where(DocumentVersion.document_id.in_([d.id for d in documents]))))
    by_id = {v.id: v for v in version_rows}
    latest = {}
    pending_versions = {}
    for version in version_rows:
        if version.publish_status == "pending":
            pending_versions.setdefault(version.document_id, []).append(version.version_no)
        if version.document_id not in latest or latest[version.document_id].version_no < version.version_no:
            latest[version.document_id] = version
    feedback_counts = dict((await db.execute(select(FeedbackCase.linked_document_id, func.count()).where(
        FeedbackCase.linked_document_id.in_([d.id for d in documents])).group_by(FeedbackCase.linked_document_id))).all())
    case_counts = await _latest_eval_case_counts(
        db,
        {d.knowledge_base_id for d in documents},
        {d.id for d in documents},
    )
    result = []
    for document, kb_name in rows:
        v = latest.get(document.id)
        reasons = []
        if v:
            for key, states in (("quality_status", {"degraded", "failed"}), ("review_status", {"pending"}),
                                ("publish_status", {"pending"}), ("index_status", {"failed"})):
                if getattr(v, key) in states:
                    reasons.append(f"{key}:{getattr(v, key)}")
            if v.duplicate_of_version_id:
                reasons.append("duplicate")
        if document.id in pending_versions and "publish_status:pending" not in reasons:
            reasons.append("publish_status:pending")
        if document.status == "failed":
            reasons.append("ingestion_failed")
        applicability = getattr(document, "applicability", None)
        if applicability and applicability.possible_conflicts:
            reasons.append("possible_conflict")
        served = by_id.get(document.current_version_id)
        result.append({"id": document.id, "filename": document.filename,
            "knowledge_base_id": document.knowledge_base_id, "kb_name": kb_name,
            "status": document.status, "current_version_id": document.current_version_id,
            "version_no": served.version_no if served else None,
            "pending_versions": sorted(pending_versions.get(document.id, [])),
            "candidate_version_no": v.version_no if v and v.id != document.current_version_id else None,
            "candidate_status": {"quality": v.quality_status, "publish": v.publish_status, "index": v.index_status} if v and v.id != document.current_version_id else None,
            "quality_status": served.quality_status if served else "unassessed",
            "quality_score": served.quality_score if served else None,
            "publish_status": served.publish_status if served else None,
            "applicability": applicability, "governance_reasons": reasons,
            "feedback_count": feedback_counts.get(document.id, 0), "eval_case_count": case_counts.get(document.id, 0)})
    return result


async def get_data_overview(
    db: AsyncSession,
    scope,
    *,
    kb_id: uuid.UUID | None = None,
    can_snapshot: bool = False,
) -> dict:
    """Aggregate daily data operations health for the authorized scope."""
    docs = list(await db.scalars(select(Document).where(Document.knowledge_base_id.in_(scope))))
    doc_ids = [d.id for d in docs]
    kb_ids = {d.knowledge_base_id for d in docs}

    version_rows = (
        list(await db.scalars(select(DocumentVersion).where(DocumentVersion.document_id.in_(doc_ids))))
        if doc_ids
        else []
    )
    by_id = {v.id: v for v in version_rows}
    latest: dict[uuid.UUID, DocumentVersion] = {}
    for version in version_rows:
        if version.document_id not in latest or latest[version.document_id].version_no < version.version_no:
            latest[version.document_id] = version

    day = business_today()
    described = await describe_documents(db, docs, today=day) if docs else {}
    conflicts = await served_conflicts(db, docs, today=day) if docs else {}
    feedback_doc_ids = (
        set(await db.scalars(select(FeedbackCase.linked_document_id).where(
            FeedbackCase.linked_document_id.in_(doc_ids)).distinct()))
        if doc_ids
        else set()
    )
    eval_counts = await _latest_eval_case_counts(db, kb_ids, set(doc_ids))

    assets_summary = {
        "total": len(docs),
        "indexed": 0,
        "failed": 0,
        "processing": 0,
        "governance_todo": 0,
        "with_feedback": len(feedback_doc_ids),
        "with_eval": sum(1 for c in eval_counts.values() if c > 0),
        "candidate_pending": sum(v.publish_status == "pending" for v in version_rows),
    }
    quality_summary = {"passed": 0, "degraded": 0, "failed": 0, "unassessed": 0}
    applicability_summary = {
        "effective": 0,
        "expired": 0,
        "not_yet_effective": 0,
        "superseded": 0,
        "conflicts": 0,
    }

    pending_docs = {v.document_id for v in version_rows if v.publish_status == "pending"}
    for doc in docs:
        if doc.status == "indexed":
            assets_summary["indexed"] += 1
        elif doc.status == "failed":
            assets_summary["failed"] += 1
        elif doc.status in {"pending", "processing", "uploaded", "parsing", "indexing"}:
            assets_summary["processing"] += 1

        served = by_id.get(doc.current_version_id)
        q_status = (served.quality_status if served else "unassessed") or "unassessed"
        if q_status in quality_summary:
            quality_summary[q_status] += 1
        else:
            quality_summary["unassessed"] += 1

        app_info = described.get(doc.id)
        if app_info:
            if app_info.served:
                applicability_summary["effective"] += 1
            elif app_info.status in applicability_summary:
                applicability_summary[app_info.status] += 1
        has_conflict = bool(conflicts.get(doc.id))
        if has_conflict:
            applicability_summary["conflicts"] += 1

        v = latest.get(doc.id)
        is_todo = (
            doc.status == "failed"
            or doc.id in pending_docs
            or has_conflict
            or bool(
                v
                and (
                    v.quality_status in {"degraded", "failed"}
                    or v.review_status == "pending"
                    or v.publish_status == "pending"
                    or v.index_status == "failed"
                    or v.duplicate_of_version_id is not None
                )
            )
        )
        if is_todo:
            assets_summary["governance_todo"] += 1

    cutoff_24h = datetime.now(timezone.utc) - timedelta(hours=24)
    cutoff_24h_naive = cutoff_24h.replace(tzinfo=None)
    all_recent_jobs = list(await db.scalars(
        select(IngestJob)
        .outerjoin(Document, Document.id == IngestJob.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == func.coalesce(Document.knowledge_base_id, IngestJob.knowledge_base_id))
        .where(
            KnowledgeBase.id.in_(scope),
            or_(
                IngestJob.created_at >= cutoff_24h_naive,
                IngestJob.status.in_(["pending", "running", "cancel_requested"]),
            ),
        )
    ))
    jobs_24h = {
        "total": 0,
        "running": 0,
        "pending": 0,
        "completed": 0,
        "failed": 0,
        "cancelled": 0,
    }
    for job in all_recent_jobs:
        st = job.status or ""
        if st in {"running", "cancel_requested"}:
            jobs_24h["running"] += 1
        elif st == "pending":
            jobs_24h["pending"] += 1
        created = job.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created >= cutoff_24h:
                jobs_24h["total"] += 1
                if st in {"completed", "indexed", "done"}:
                    jobs_24h["completed"] += 1
                elif st == "failed":
                    jobs_24h["failed"] += 1
                elif st == "cancelled":
                    jobs_24h["cancelled"] += 1

    finished = jobs_24h["completed"] + jobs_24h["failed"]
    jobs_24h["success_rate"] = round(jobs_24h["completed"] / finished, 4) if finished > 0 else None

    snapshots_summary = None
    if kb_id is not None and can_snapshot:
        snap_rows = list(await db.scalars(
            select(KnowledgeSnapshot)
            .where(KnowledgeSnapshot.knowledge_base_id == kb_id)
            .order_by(KnowledgeSnapshot.created_at.desc())
            .limit(200)
        ))
        avail = 0
        unavail = 0
        for row in snap_rows:
            status_val, _ = await diagnose_snapshot(db, row)
            if status_val == "available":
                avail += 1
            else:
                unavail += 1
        snapshots_summary = {"total": len(snap_rows), "available": avail, "unavailable": unavail}

    return {
        "assets": assets_summary,
        "quality": quality_summary,
        "applicability": applicability_summary,
        "jobs_24h": jobs_24h,
        "snapshots": snapshots_summary,
    }


async def list_data_jobs(db: AsyncSession, scope, limit: int = 100, offset: int = 0) -> list[dict]:
    rows = (await db.execute(select(IngestJob, Document.filename, KnowledgeBase.id, KnowledgeBase.name)
        .outerjoin(Document, Document.id == IngestJob.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == func.coalesce(Document.knowledge_base_id, IngestJob.knowledge_base_id))
        .where(KnowledgeBase.id.in_(scope)).order_by(IngestJob.created_at.desc(), IngestJob.id).limit(limit).offset(offset))).all()
    return [{**{c.name: getattr(job, c.name) for c in IngestJob.__table__.columns},
             "manual_retry_allowed": job.manual_retry_allowed,
             "filename": filename, "kb_id": kb_id, "kb_name": kb_name} for job, filename, kb_id, kb_name in rows]


async def get_data_supply_summary(db: AsyncSession, user, kb_id: uuid.UUID) -> dict:
    """数据中台双下游供给摘要（受运营权限与逐样本实时来源复验保护）。

    下游一：知识检索语料快照供给；
    下游二：线上脱敏样本回流、验收配额/防泄漏预检与版本化评测题集供给。
    不返回内部 used_sample_ids 或任何已撤权样本的正文/作者信息。
    """
    from fastapi import HTTPException
    from app.evaluation.eligibility import development_conflicts, overlaps
    from app.services import evaluation_operations_service as operations
    from app.services.evaluation_platform_service import dataset_requires_snapshot

    kb = await operations.check_operations_access(db, user, kb_id)
    day = business_today()
    served_doc_count = int(await db.scalar(
        select(func.count(Document.id)).where(
            Document.knowledge_base_id == kb.id,
            Document.current_version_id.is_not(None),
            applicable_condition(day),
        )
    ) or 0)
    runtime = await get_effective_settings(db)
    emb_id = embedding_identity(runtime)
    safe_embedding = {
        "embedding_provider": emb_id.get("embedding_provider"),
        "embedding_model": emb_id.get("embedding_model"),
        "embedding_dim": emb_id.get("embedding_dim"),
    }

    snap_rows = list(await db.scalars(
        select(KnowledgeSnapshot)
        .where(KnowledgeSnapshot.knowledge_base_id == kb.id)
        .order_by(KnowledgeSnapshot.created_at.desc())
        .limit(200)
    ))
    snap_status_map: dict[uuid.UUID, tuple[str, str | None]] = {}
    avail_snaps = unavail_snaps = 0
    latest_snapshot = None
    for idx, row in enumerate(snap_rows):
        st, reason_code = await diagnose_snapshot(db, row)
        snap_status_map[row.id] = (st, reason_code)
        if st == "available":
            avail_snaps += 1
        else:
            unavail_snaps += 1
        if idx == 0:
            latest_snapshot = {
                "id": row.id,
                "name": row.name,
                "business_date": row.business_date,
                "content_hash": row.content_hash,
                "version_count": len((row.manifest or {}).get("versions") or []),
                "status": st,
                "unavailable_reason": SNAPSHOT_REASON_CODES.get(reason_code, reason_code) if reason_code else None,
                "created_at": row.created_at,
            }

    policy = await db.scalar(
        select(EvaluationSamplingPolicy).where(EvaluationSamplingPolicy.knowledge_base_id == kb.id)
    )
    last_res = (policy.last_result or {}) if policy else {}
    used_ids: set[str] = set(str(x) for x in last_res.get("used_sample_ids", []))

    datasets = list(await db.scalars(
        select(EvalDataset).where(EvalDataset.knowledge_base_id == kb.id).order_by(EvalDataset.created_at.desc())
    ))
    dataset_by_id = {d.id: d for d in datasets}
    candidate_online = dataset_by_id.get(policy.dataset_id) if (policy and policy.dataset_id) else None
    online_dataset = (
        candidate_online
        if candidate_online is not None
        and (candidate_online.evaluation_config or {}).get("dataset_role") == "online"
        else None
    )
    if online_dataset is None:
        online_dataset = next(
            (d for d in reversed(datasets) if (d.evaluation_config or {}).get("dataset_role") == "online"),
            None,
        )

    all_versions = list(await db.scalars(
        select(EvalDatasetVersion)
        .join(EvalDataset, EvalDataset.id == EvalDatasetVersion.dataset_id)
        .where(EvalDataset.knowledge_base_id == kb.id)
        .order_by(EvalDatasetVersion.created_at.desc(), EvalDatasetVersion.version_no.desc())
    ))
    if online_dataset is not None:
        for v in all_versions:
            if v.dataset_id == online_dataset.id:
                used_ids.update(str(c["source_sample_id"]) for c in (v.cases or []) if isinstance(c, dict) and c.get("source_sample_id"))
        used_ids.update(
            str(c["source_sample_id"])
            for c in (online_dataset.draft_cases or [])
            if isinstance(c, dict) and c.get("source_sample_id")
        )

    samples = list(await db.scalars(
        select(EvaluationSample)
        .where(EvaluationSample.knowledge_base_id == kb.id)
        .order_by(EvaluationSample.created_at.desc(), EvaluationSample.id)
    ))
    visible_pending = visible_annotated = revoked_or_unavailable = 0
    pending_by_kind = {"rag": 0, "agent": 0}
    annotated_by_kind = {"rag": 0, "agent": 0}
    annotated_by_source = {"message": 0, "feedback": 0}
    unused_annotated_cases: list[dict] = []

    for sample in samples:
        try:
            await operations._check_sample(db, user, sample, kb)
        except (HTTPException, ValueError):
            revoked_or_unavailable += 1
            continue
        skind = "agent" if (sample.snapshot or {}).get("kind") == "agent" else "rag"
        if sample.status == "pending":
            visible_pending += 1
            pending_by_kind[skind] += 1
        elif sample.status == "annotated":
            try:
                annotated_case = operations._annotation(sample.annotation, sample)
            except ValueError:
                revoked_or_unavailable += 1
                continue
            visible_annotated += 1
            annotated_by_kind[skind] += 1
            if sample.source_kind in annotated_by_source:
                annotated_by_source[sample.source_kind] += 1
            if str(sample.id) not in used_ids:
                unused_annotated_cases.append(annotated_case)

    unused_conflicts = (
        await development_conflicts(db, kb.id, unused_annotated_cases, viewer=user)
        if unused_annotated_cases
        else []
    )
    conflicted_unused_ids = {str(c.get("case_id")) for c in unused_conflicts}
    unused_clean_cases = [c for c in unused_annotated_cases if str(c.get("case_id")) not in conflicted_unused_ids]

    # Collect latest published core cases (that pass source checks) for core/online overlap preflight.
    core_cases: list[dict] = []
    seen_core_datasets: set[uuid.UUID] = set()
    for v in all_versions:
        d = dataset_by_id.get(v.dataset_id)
        role = (v.evaluation_config or (d.evaluation_config if d else {}) or {}).get("dataset_role")
        if role != "core" or v.dataset_id in seen_core_datasets:
            continue
        try:
            await operations.validate_source_cases(db, user, v.cases, kb.id)
        except (HTTPException, ValueError):
            continue
        seen_core_datasets.add(v.dataset_id)
        core_cases.extend(c for c in (v.cases or []) if isinstance(c, dict))

    online_preflight = None
    if online_dataset is not None:
        draft_rows = list(online_dataset.draft_cases or [])
        valid_draft: list[dict] = []
        revoked_draft = 0
        seen_draft_sources: set[str] = set()
        for c in draft_rows:
            if not isinstance(c, dict) or not c.get("source_sample_id"):
                revoked_draft += 1
                continue
            sid = str(c["source_sample_id"])
            if sid in seen_draft_sources:
                revoked_draft += 1
                continue
            try:
                await operations.validate_source_cases(db, user, [c], kb.id, check_annotation=True)
            except (HTTPException, ValueError):
                revoked_draft += 1
                continue
            seen_draft_sources.add(sid)
            valid_draft.append(c)
        rag_draft = sum(1 for c in valid_draft if c.get("kind", online_dataset.kind) == "rag")
        agent_draft = sum(1 for c in valid_draft if c.get("kind", online_dataset.kind) == "agent")
        draft_dev_conflicts = (
            await development_conflicts(db, kb.id, valid_draft, viewer=user) if valid_draft else []
        )
        draft_core_overlaps = overlaps(valid_draft, core_cases) if (valid_draft and core_cases) else []
        reasons: list[str] = []
        if revoked_draft > 0:
            reasons.append("revoked_sources_in_draft")
        if len(valid_draft) < 100:
            reasons.append("total_below_100")
        if rag_draft < 20:
            reasons.append("rag_below_20")
        if agent_draft < 20:
            reasons.append("agent_below_20")
        if draft_dev_conflicts:
            reasons.append("development_leakage")
        if draft_core_overlaps:
            reasons.append("core_overlap")
        online_preflight = {
            "dataset_id": online_dataset.id,
            "dataset_name": online_dataset.name,
            "total_draft_cases": len(draft_rows),
            "valid_cases": len(valid_draft),
            "revoked_or_invalid_cases": revoked_draft,
            "rag_cases": rag_draft,
            "agent_cases": agent_draft,
            "development_conflict_count": len(draft_dev_conflicts),
            "development_conflict_case_ids": [str(c.get("case_id")) for c in draft_dev_conflicts[:20]],
            "core_overlap_count": len(draft_core_overlaps),
            "acceptance_ready": not reasons,
            "blocking_reasons": reasons,
        }

    # Aggregate task & open issue consumption per dataset_version_id.
    task_rows = (await db.execute(
        select(
            EvaluationTask.dataset_version_id,
            func.count(EvaluationTask.id),
            func.sum(sql_case((EvaluationTask.status == "completed", 1), else_=0)),
        )
        .where(EvaluationTask.knowledge_base_id == kb.id, EvaluationTask.dataset_version_id.is_not(None))
        .group_by(EvaluationTask.dataset_version_id)
    )).all()
    task_stats = {vid: (int(total or 0), int(done or 0)) for vid, total, done in task_rows}

    issue_rows = (await db.execute(
        select(EvaluationTask.dataset_version_id, func.count(EvaluationIssue.id))
        .join(EvaluationIssue, EvaluationIssue.task_id == EvaluationTask.id)
        .where(
            EvaluationIssue.knowledge_base_id == kb.id,
            EvaluationTask.dataset_version_id.is_not(None),
            EvaluationIssue.status.not_in(["resolved", "dismissed"]),
        )
        .group_by(EvaluationTask.dataset_version_id)
    )).all()
    open_issues_by_ver = {vid: int(cnt or 0) for vid, cnt in issue_rows}

    published_packages: list[dict] = []
    for v in all_versions[:30]:
        d = dataset_by_id.get(v.dataset_id)
        if not d:
            continue
        try:
            await operations.validate_source_cases(db, user, v.cases, kb.id)
        except (HTTPException, ValueError):
            continue
        vcases = [c for c in (v.cases or []) if isinstance(c, dict)]
        role = (v.evaluation_config or d.evaluation_config or {}).get("dataset_role", "core")
        needs_snap = dataset_requires_snapshot(v.kind, vcases)
        snap_st = None
        if v.snapshot_id:
            if v.snapshot_id in snap_status_map:
                snap_st = snap_status_map[v.snapshot_id][0]
            else:
                snap_obj = await db.get(KnowledgeSnapshot, v.snapshot_id)
                snap_st = (await diagnose_snapshot(db, snap_obj))[0] if snap_obj else "unavailable"
        rag_cnt = (
            0
            if v.kind == "agent_contract"
            else sum(1 for c in vcases if c.get("kind", v.kind) == "rag")
        )
        agent_cnt = (
            len(vcases)
            if v.kind == "agent_contract"
            else sum(1 for c in vcases if c.get("kind", v.kind) in {"agent", "agent_contract"})
        )
        dev_conflict_cnt = 0
        if role in {"core", "online"} and vcases and v.kind != "agent_contract":
            dev_conflict_cnt = len(await development_conflicts(db, kb.id, vcases, viewer=user))
        t_total, t_done = task_stats.get(v.id, (0, 0))
        published_packages.append({
            "dataset_id": d.id,
            "dataset_name": d.name,
            "version_id": v.id,
            "version_no": v.version_no,
            "dataset_role": role,
            "kind": v.kind,
            "dataset_hash": v.dataset_hash,
            "contract_version": (v.evaluation_config or {}).get("contract_version", "evaluation-quality/v1"),
            "requires_snapshot": needs_snap,
            "snapshot_id": v.snapshot_id,
            "snapshot_status": snap_st,
            "case_count": len(vcases),
            "rag_count": rag_cnt,
            "agent_count": agent_cnt,
            "development_conflict_count": dev_conflict_cnt,
            "task_count": t_total,
            "completed_task_count": t_done,
            "open_issue_count": open_issues_by_ver.get(v.id, 0),
            "created_at": v.created_at,
        })

    target_size = policy.target_size if policy else 100
    existing_online_len = len(online_dataset.draft_cases or []) if online_dataset else 0
    rotation_required = (
        target_size
        if existing_online_len == 0
        else max(target_size - existing_online_len, math.ceil(target_size * 0.25))
    )
    # Needed import for math.ceil: computed below without top-level change if needed.
    return {
        "knowledge_base_id": kb.id,
        "knowledge_base_name": kb.name,
        "retrieval_supply": {
            "served_documents": served_doc_count,
            "business_date": day.isoformat(),
            "embedding_identity": safe_embedding,
            "snapshots": {
                "total": len(snap_rows),
                "available": avail_snaps,
                "unavailable": unavail_snaps,
                "latest": latest_snapshot,
            },
        },
        "evaluation_supply": {
            "sampling": {
                "enabled": bool(policy.enabled) if policy else False,
                "target_size": target_size,
                "dataset_id": policy.dataset_id if policy else (online_dataset.id if online_dataset else None),
                "last_collected_at": (getattr(policy, "last_collected_at", None) or last_res.get("collected_at")) if policy else None,
                "next_refresh_at": policy.next_refresh_at if policy else None,
                "rotation_status": last_res.get("rotation_status", "not_configured" if not policy else "idle"),
                "rotation_required": int(last_res.get("required", rotation_required)),
                "rotation_available": len(unused_annotated_cases),
                "rotation_clean_available": len(unused_clean_cases),
                "shortage": max(0, int(last_res.get("required", rotation_required)) - len(unused_annotated_cases)),
                "blocked_error": last_res.get("error"),
            },
            "sample_pool": {
                "visible_pending": visible_pending,
                "visible_annotated": visible_annotated,
                "revoked_or_unavailable": revoked_or_unavailable,
                "pending_by_kind": pending_by_kind,
                "annotated_by_kind": annotated_by_kind,
                "annotated_by_source": annotated_by_source,
                "unused_annotated": len(unused_annotated_cases),
                "unused_acceptance_eligible": len(unused_clean_cases),
            },
            "online_draft_preflight": online_preflight,
            "published_packages": published_packages,
        },
    }
