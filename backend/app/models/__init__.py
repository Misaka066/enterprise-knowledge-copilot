"""导入全部模型,确保 Base.metadata 完整(供 create_all / alembic autogenerate)。"""
from app.models.base import Base  # noqa: F401
from app.models.chunk import Chunk  # noqa: F401
from app.models.chat_turn_lease import ChatTurnLease  # noqa: F401
from app.models.conversation import (  # noqa: F401
    Citation,
    Conversation,
    ConversationKnowledgeBase,
    Message,
    MessageTrace,
)
from app.models.document import Document, DocumentFingerprint, DocumentVersion  # noqa: F401
from app.models.document_asset import DocumentAsset  # noqa: F401
from app.models.eval import EvalQuestion, EvalRun  # noqa: F401
from app.models.feedback import Feedback, FeedbackCase  # noqa: F401
from app.models.graph import Entity, EntityMention, Relation  # noqa: F401
from app.models.ingest_job import IngestJob  # noqa: F401
from app.models.audit import AuditLog  # noqa: F401
from app.models.agent import AgentRun, AgentStep, Approval, ExternalWriteOperation  # noqa: F401
from app.models.knowledge_base import KnowledgeBase  # noqa: F401
from app.models.model_cost import ModelCostBucket, ModelCostEntry, UserCostBucket  # noqa: F401
from app.models.model_price import ModelPriceQuote  # noqa: F401
from app.models.provider_connection import ProviderConnection  # noqa: F401
from app.models.quality_sample import QualitySample  # noqa: F401
from app.models.memory import Memory, MemorySuppression  # noqa: F401
from app.models.permission import Permission  # noqa: F401
from app.models.setting import AppSetting  # noqa: F401
from app.models.service_ticket import ServiceTicket  # noqa: F401
from app.models.user import User, UserPreference  # noqa: F401
from app.models.workspace import Workspace, WorkspaceAiPolicy, WorkspaceCostBucket, WorkspaceMember  # noqa: F401

__all__ = [
    "Base",
    "User",
    "UserPreference",
    "Workspace",
    "WorkspaceMember",
    "WorkspaceAiPolicy",
    "WorkspaceCostBucket",
    "Memory",
    "MemorySuppression",
    "KnowledgeBase",
    "ModelCostBucket",
    "ModelCostEntry",
    "UserCostBucket",
    "ModelPriceQuote",
    "ProviderConnection",
    "QualitySample",
    "Permission",
    "AppSetting",
    "Document",
    "DocumentFingerprint",
    "DocumentAsset",
    "DocumentVersion",
    "Chunk",
    "ChatTurnLease",
    "Conversation",
    "ConversationKnowledgeBase",
    "Message",
    "Citation",
    "Feedback",
    "FeedbackCase",
    "IngestJob",
    "AuditLog",
    "AgentRun",
    "AgentStep",
    "Approval",
    "ExternalWriteOperation",
    "ServiceTicket",
    "EvalQuestion",
    "EvalRun",
    "Entity",
    "Relation",
    "EntityMention",
]

from app.models.evaluation_platform import (KnowledgeSnapshot, EvalDataset, EvalDatasetVersion, EvaluationTask, RegressionPolicy, EvaluationEvent)  # noqa: F401
from app.models.acceptance_budget import WorkspaceAcceptanceBudget  # noqa: F401
