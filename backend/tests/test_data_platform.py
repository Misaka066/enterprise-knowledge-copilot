"""Data console overview and drill-down must agree on the same business day."""

from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.v1 import data_platform as api
from app.models.document import Document, DocumentVersion
from app.retrieval.applicability import use_business_date
from tests.test_business_integrity import scope as scope


@pytest.mark.asyncio
async def test_non_applicable_assets_match_overview_before_pagination(scope):
    day = date(2026, 12, 12)
    db = scope.db

    async def published(filename, **period):
        # The unrelated candidate sorts first, exposing a filter applied *after* LIMIT.
        doc = Document(knowledge_base_id=scope.kb.id, filename=filename, status="indexed", **period)
        db.add(doc)
        await db.flush()
        version = DocumentVersion(
            document_id=doc.id,
            file_path="/unused",
            publish_status="published",
            quality_status="passed",
            index_status="indexed",
            is_current=True,
        )
        db.add(version)
        await db.flush()
        doc.current_version_id = version.id
        doc.updated_at = scope.doc.created_at - timedelta(days=1)
        return doc

    expired = await published("expired.md", effective_until=day - timedelta(days=1))
    future = await published("future.md", effective_from=day + timedelta(days=1))
    old = await published("old.md")
    await published("successor.md", effective_from=day, supersedes_document_id=old.id)
    # Both endpoints are inclusive; a pending candidate does not change applicability.
    scope.doc.effective_from = scope.doc.effective_until = day
    scope.candidate.publish_status = "pending"
    await db.commit()

    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user] = lambda: scope.user
    app.dependency_overrides[api.get_db] = lambda: db
    params = {"workspace_id": str(scope.kb.workspace_id)}
    with use_business_date(day):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            overview = (await client.get("/data/overview", params=params)).raise_for_status().json()
            assert overview["snapshots"] is None
            assert overview["applicability"] == {
                "effective": 2,
                "expired": 1,
                "not_yet_effective": 1,
                "superseded": 1,
                "conflicts": 0,
            }
            params.update(facet="non_applicable", limit=1)
            rows = []
            for offset in range(4):
                response = await client.get("/data/assets", params={**params, "offset": offset})
                page = response.raise_for_status().json()
                assert len(page) == (1 if offset < 3 else 0)
                rows.extend(page)

    assert {row["id"]: row["applicability"]["status"] for row in rows} == {
        str(expired.id): "expired",
        str(future.id): "not_yet_effective",
        str(old.id): "superseded",
    }
    assert all(
        row["publish_status"] == "published" and row["candidate_version_no"] is None for row in rows
    )
