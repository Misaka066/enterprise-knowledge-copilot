"""知识快照和工作区数据治理聚合。权限在 API 入口校验。"""
import uuid
from datetime import date

from sqlalchemy import func, select, or_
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


async def list_assets(db: AsyncSession, scope, q: str = "", limit: int = 100, offset: int = 0, governance_only: bool = False) -> list[dict]:
    stmt = select(Document, KnowledgeBase.name).join(KnowledgeBase).where(Document.knowledge_base_id.in_(scope))
    if governance_only:
        # Only lightweight served metadata is needed to detect applicability conflicts.
        candidates = (await db.execute(select(Document.id, Document.knowledge_base_id, Document.filename)
            .where(Document.knowledge_base_id.in_(scope), Document.current_version_id.isnot(None),
                   applicable_condition(business_today())))).all()
        conflict_ids = list(possible_conflicts(list(candidates)))
        latest_version = aliased(DocumentVersion)
        latest_id = (select(DocumentVersion.id).where(DocumentVersion.document_id == Document.id)
            .order_by(DocumentVersion.version_no.desc()).limit(1).correlate(Document).scalar_subquery())
        stmt = stmt.outerjoin(latest_version, latest_version.id == latest_id).where(or_(
            Document.status == "failed", Document.id.in_(conflict_ids),
            latest_version.quality_status.in_(["degraded", "failed"]),
            latest_version.review_status == "pending", latest_version.publish_status == "pending",
            latest_version.index_status == "failed", latest_version.duplicate_of_version_id.isnot(None)))
    if q.strip():
        stmt = stmt.where(Document.filename.ilike(f"%{q.strip()}%"))
    rows = (await db.execute(stmt.order_by(Document.updated_at.desc(), Document.id).limit(limit).offset(offset))).all()
    documents = [row[0] for row in rows]
    if not documents:
        return []
    described = await describe_documents(db, documents)
    conflicts = await served_conflicts(db, documents)
    for d in documents:
        a = described[d.id]
        d.__dict__["applicability"] = DocumentApplicabilityOut(
            status=a.status, effective_from=a.effective_from, effective_until=a.effective_until,
            superseded_by_document_id=a.superseded_by_document_id, note=a.note,
            possible_conflicts=[DocumentConflictOut(document_id=i, filename=n) for i,n in conflicts.get(d.id, [])])
    version_rows = list(await db.scalars(select(DocumentVersion).where(DocumentVersion.document_id.in_([d.id for d in documents]))))
    by_id = {v.id: v for v in version_rows}
    latest = {}
    for version in version_rows:
        if version.document_id not in latest or latest[version.document_id].version_no < version.version_no:
            latest[version.document_id] = version
    feedback_counts = dict((await db.execute(select(FeedbackCase.linked_document_id, func.count()).where(
        FeedbackCase.linked_document_id.in_([d.id for d in documents])).group_by(FeedbackCase.linked_document_id))).all())
    # Count legacy questions and published-version cases. Multiple anchors for
    # one document in one case count once; distinct frozen versions count separately.
    wanted = {str(d.id): d.id for d in documents}
    case_counts = {}
    legacy_cases = (await db.execute(select(EvalQuestion.expected_doc_id, EvalQuestion.evidence_anchors)
        .where(EvalQuestion.knowledge_base_id.in_({d.knowledge_base_id for d in documents})))).all()
    frozen_cases = (await db.execute(select(EvalDatasetVersion.cases).join(EvalDataset)
        .where(EvalDataset.knowledge_base_id.in_({d.knowledge_base_id for d in documents})))).scalars()
    cases_to_count = [{"expected_doc_id": doc_id, "evidence_anchors": anchors}
                      for doc_id, anchors in legacy_cases]
    cases_to_count.extend(case for cases in frozen_cases for case in cases)
    for case in cases_to_count:
        linked = {str(case.get("expected_doc_id"))}
        linked.update(str(a.get("document_id")) for a in case.get("evidence_anchors") or [] if isinstance(a, dict))
        for linked_id in linked & wanted.keys():
            doc_id = wanted[linked_id]
            case_counts[doc_id] = case_counts.get(doc_id, 0) + 1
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
            "candidate_version_no": v.version_no if v and v.id != document.current_version_id else None,
            "candidate_status": {"quality": v.quality_status, "publish": v.publish_status, "index": v.index_status} if v and v.id != document.current_version_id else None,
            "quality_status": served.quality_status if served else "unassessed",
            "quality_score": served.quality_score if served else None,
            "publish_status": served.publish_status if served else None,
            "applicability": applicability, "governance_reasons": reasons,
            "feedback_count": feedback_counts.get(document.id, 0), "eval_case_count": case_counts.get(document.id, 0)})
    return result


async def list_data_jobs(db: AsyncSession, scope, limit: int = 100, offset: int = 0) -> list[dict]:
    rows = (await db.execute(select(IngestJob, Document.filename, KnowledgeBase.id, KnowledgeBase.name)
        .outerjoin(Document, Document.id == IngestJob.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == func.coalesce(Document.knowledge_base_id, IngestJob.knowledge_base_id))
        .where(KnowledgeBase.id.in_(scope)).order_by(IngestJob.created_at.desc(), IngestJob.id).limit(limit).offset(offset))).all()
    return [{**{c.name: getattr(job, c.name) for c in IngestJob.__table__.columns},
             "filename": filename, "kb_id": kb_id, "kb_name": kb_name} for job, filename, kb_id, kb_name in rows]
