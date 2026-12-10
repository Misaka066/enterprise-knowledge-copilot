from fastapi import APIRouter

from app.api.v1 import (
    auth,
    data_platform,
    evaluation_platform,
    evaluation_workbench,
    evaluation_experiments,
    agent_runs,
    audit,
    chat,
    citations,
    documents,
    eval,
    feedback,
    feedback_cases,
    ingest_jobs,
    knowledge_bases,
    retrieval_debug,
    settings,
    users,
    workspaces,
    memories,
    provider_connections,
    model_prices,
    operations,
    assistant,
    preferences,
    quality_samples,
)

api_router = APIRouter()
api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
api_router.include_router(agent_runs.router, tags=["agent-runs"])
api_router.include_router(audit.router, tags=["audit"])
api_router.include_router(knowledge_bases.router, prefix="/knowledge-bases", tags=["knowledge-bases"])
api_router.include_router(documents.router, tags=["documents"])
api_router.include_router(ingest_jobs.router, tags=["jobs"])
api_router.include_router(chat.router, tags=["chat"])
api_router.include_router(citations.router, tags=["chat"])
api_router.include_router(assistant.router, tags=["assistant"])
api_router.include_router(preferences.router, tags=["preferences"])
api_router.include_router(retrieval_debug.router, tags=["retrieval"])
api_router.include_router(feedback.router, tags=["feedback"])
api_router.include_router(feedback_cases.router, tags=["feedback-cases"])
api_router.include_router(eval.router, tags=["eval"])
api_router.include_router(settings.router, tags=["settings"])
api_router.include_router(users.router, tags=["users"])
api_router.include_router(workspaces.router, tags=["workspaces"])
api_router.include_router(memories.router, tags=["memories"])
api_router.include_router(provider_connections.router, tags=["provider-connections"])
api_router.include_router(model_prices.router, tags=["model-prices"])
api_router.include_router(operations.router, tags=["operations"])
api_router.include_router(quality_samples.router, tags=["quality-samples"])

api_router.include_router(data_platform.router)
api_router.include_router(evaluation_platform.router)
api_router.include_router(evaluation_workbench.router)
api_router.include_router(evaluation_experiments.router)
