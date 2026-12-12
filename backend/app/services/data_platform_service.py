"""知识快照和工作区数据治理聚合。权限在 API 入口校验。"""
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, func, select, or_, exists
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.evaluation.provenance import sha256
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.evaluation_platform import KnowledgeSnapshot, EvalDataset, EvalDatasetVersion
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
