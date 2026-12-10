"""工单 Adapter seam：本地数据库实现与可选 Jira REST 实现。"""
import uuid
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import isolated_read_session
from app.models.service_ticket import ServiceTicket
from app.providers.resilience import retry_async, retry_read_async


class TicketAdapterError(RuntimeError):
    pass


@dataclass(frozen=True)
class WriteReconciliation:
    # succeeded | not_found | indeterminate
    state: str
    ticket: dict[str, Any] | None = None
    note: str = ""


class TicketAdapter(Protocol):
    async def get_ticket(
        self, *, db: AsyncSession, knowledge_base_id: uuid.UUID, ticket_key: str
    ) -> dict[str, Any] | None:
        ...

    async def create_ticket(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        requester_id: uuid.UUID,
        summary: str,
        description: str,
        priority: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        ...

    async def update_ticket(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        ticket_key: str,
        status: str | None,
        comment: str | None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        ...

    async def reconcile_write(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        operation: str,
        arguments: dict[str, Any],
        idempotency_key: str,
        external_id: str | None,
    ) -> WriteReconciliation:
        ...


def ticket_payload(ticket: ServiceTicket) -> dict[str, Any]:
    return {
        "key": ticket.ticket_key,
        "summary": ticket.summary,
        "description": ticket.description,
        "priority": ticket.priority,
        "status": ticket.status,
        "provider": ticket.provider,
    }


class LocalTicketAdapter:
    """用于本地演示与测试的持久化 Adapter，不访问外部网络。"""

    async def get_ticket(
        self, *, db: AsyncSession, knowledge_base_id: uuid.UUID, ticket_key: str
    ) -> dict[str, Any] | None:
        async def attempt() -> ServiceTicket | None:
            async with isolated_read_session(db) as read_db:
                return await read_db.scalar(
                    select(ServiceTicket).where(
                        ServiceTicket.knowledge_base_id == knowledge_base_id,
                        ServiceTicket.ticket_key == ticket_key,
                    )
                )

        ticket = await retry_read_async(attempt)
        return ticket_payload(ticket) if ticket is not None else None

    async def create_ticket(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        requester_id: uuid.UUID,
        summary: str,
        description: str,
        priority: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        existing = await db.scalar(
            select(ServiceTicket).where(ServiceTicket.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return ticket_payload(existing)

        ticket_id = uuid.uuid4()
        ticket = ServiceTicket(
            id=ticket_id,
            knowledge_base_id=knowledge_base_id,
            requester_id=requester_id,
            ticket_key=f"IT-{ticket_id.hex[:8].upper()}",
            summary=summary,
            description=description,
            priority=priority,
            idempotency_key=idempotency_key,
        )
        db.add(ticket)
        await db.flush()
        return ticket_payload(ticket)

    async def update_ticket(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        ticket_key: str,
        status: str | None,
        comment: str | None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        ticket = await db.scalar(
            select(ServiceTicket).where(
                ServiceTicket.knowledge_base_id == knowledge_base_id,
                ServiceTicket.ticket_key == ticket_key,
            )
        )
        if ticket is None:
            raise TicketAdapterError("ticket_not_found")
        payload = dict(ticket.provider_payload or {})
        markers = dict(payload.get("write_markers") or {})
        if ticket.idempotency_key == idempotency_key or idempotency_key in markers:
            return ticket_payload(ticket)
        if status is not None:
            ticket.status = status
        if comment is not None:
            comments = list(payload.get("comments") or [])
            comments.append(comment)
            payload["comments"] = comments
        markers[idempotency_key] = {
            "operation": "update_ticket",
            "status": status,
            "comment": comment,
        }
        payload["write_markers"] = markers
        ticket.provider_payload = payload
        return ticket_payload(ticket)

    async def reconcile_write(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        operation: str,
        arguments: dict[str, Any],
        idempotency_key: str,
        external_id: str | None,
    ) -> WriteReconciliation:
        async with isolated_read_session(db) as read_db:
            if operation == "create_ticket":
                ticket = await read_db.scalar(
                    select(ServiceTicket).where(
                        ServiceTicket.knowledge_base_id == knowledge_base_id,
                        ServiceTicket.idempotency_key == idempotency_key,
                    )
                )
                return WriteReconciliation(
                    "succeeded", ticket_payload(ticket), "local_idempotency_match"
                ) if ticket is not None else WriteReconciliation("not_found", note="local_create_absent")
            ticket_key = str(external_id or arguments.get("ticket_key") or "")
            ticket = await read_db.scalar(
                select(ServiceTicket).where(
                    ServiceTicket.knowledge_base_id == knowledge_base_id,
                    ServiceTicket.ticket_key == ticket_key,
                )
            )
            if ticket is None:
                return WriteReconciliation("not_found", note="local_ticket_absent")
            markers = dict((ticket.provider_payload or {}).get("write_markers") or {})
            if idempotency_key in markers:
                return WriteReconciliation("succeeded", ticket_payload(ticket), "local_update_marker")
            return WriteReconciliation("not_found", note="local_update_marker_absent")


class JiraTicketAdapter:
    """Jira REST v3 Adapter；仅在显式配置后才允许对外发起请求。"""

    def __init__(self, *, base_url: str, api_token: str, email: str, project_key: str) -> None:
        if not base_url or not api_token or not project_key:
            raise TicketAdapterError("jira_configuration_missing")
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.email = email
        self.project_key = project_key

    def _auth(self) -> httpx.Auth | None:
        return httpx.BasicAuth(self.email, self.api_token) if self.email else None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        retry_safe: bool = False,
        expect_json: bool = True,
    ) -> dict:
        async def request_once() -> dict:
            async with httpx.AsyncClient(timeout=settings.agent_tool_timeout_seconds) as client:
                response = await client.request(
                    method,
                    f"{self.base_url}{path}",
                    json=json,
                    auth=self._auth(),
                    headers={"Authorization": f"Bearer {self.api_token}"} if not self.email else {},
                )
                response.raise_for_status()
                return response.json() if expect_json and response.content else {}
        try:
            if retry_safe:
                return await retry_async(request_once)
            return await request_once()
        except httpx.HTTPStatusError as exc:
            raise TicketAdapterError(f"jira_http_{exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise TicketAdapterError("jira_request_failed") from exc

    @staticmethod
    def _payload(data: dict) -> dict[str, Any]:
        fields = data.get("fields") or {}
        return {
            "key": str(data.get("key") or ""),
            "summary": str(fields.get("summary") or ""),
            "description": fields.get("description") or "",
            "priority": str((fields.get("priority") or {}).get("name") or "normal"),
            "status": str((fields.get("status") or {}).get("name") or "open"),
            "provider": "jira",
        }

    @staticmethod
    def _label(idempotency_key: str) -> str:
        return f"ekc-idem-{idempotency_key}"

    @staticmethod
    def _comment_body_text(value: Any) -> str | None:
        """Extract text from Jira's legacy or ADF comment body without guessing."""
        if isinstance(value, str):
            return value
        if not isinstance(value, dict):
            return None
        parts: list[str] = []

        def visit(node: Any) -> bool:
            if not isinstance(node, dict):
                return False
            text = node.get("text")
            if text is not None:
                if not isinstance(text, str):
                    return False
                parts.append(text)
            content = node.get("content")
            if content is None:
                return True
            if not isinstance(content, list):
                return False
            return all(visit(child) for child in content)

        return "".join(parts) if visit(value) else None

    async def _find_by_label(self, idempotency_key: str) -> dict[str, Any] | None:
        jql = quote(f'labels = "{self._label(idempotency_key)}"', safe="")
        data = await self._request(
            "GET", f"/rest/api/3/search?jql={jql}&maxResults=2", retry_safe=True
        )
        issues = data.get("issues") or []
        if len(issues) > 1:
            raise TicketAdapterError("jira_idempotency_ambiguous")
        return issues[0] if issues else None

    async def get_ticket(
        self, *, db: AsyncSession, knowledge_base_id: uuid.UUID, ticket_key: str
    ) -> dict[str, Any] | None:
        # Jira 凭据是服务级的；先用本地投影把外部 key 约束到当前 KB，再允许出站读取。
        async with isolated_read_session(db) as read_db:
            mapped = await read_db.scalar(
                select(ServiceTicket).where(
                    ServiceTicket.knowledge_base_id == knowledge_base_id,
                    ServiceTicket.ticket_key == ticket_key,
                    ServiceTicket.provider == "jira",
                )
            )
        if mapped is None:
            return None
        try:
            data = await self._request("GET", f"/rest/api/3/issue/{ticket_key}", retry_safe=True)
        except TicketAdapterError as exc:
            if str(exc) == "jira_http_404":
                return None
            raise
        return self._payload(data)

    async def create_ticket(self, **kwargs: Any) -> dict[str, Any]:
        async with isolated_read_session(kwargs["db"]) as read_db:
            existing = await read_db.scalar(
                select(ServiceTicket).where(ServiceTicket.idempotency_key == kwargs["idempotency_key"])
            )
        if existing is not None:
            return ticket_payload(existing)
        existing_remote = await self._find_by_label(kwargs["idempotency_key"])
        if existing_remote is not None:
            payload = self._payload(existing_remote)
            projection = ServiceTicket(
                knowledge_base_id=kwargs["knowledge_base_id"],
                requester_id=kwargs["requester_id"],
                ticket_key=payload["key"],
                summary=payload["summary"],
                description=str(payload["description"]),
                priority=payload["priority"],
                status=payload["status"],
                idempotency_key=kwargs["idempotency_key"],
                provider="jira",
                provider_payload={"external_key": payload["key"], "idempotency_label": self._label(kwargs["idempotency_key"])},
            )
            kwargs["db"].add(projection)
            await kwargs["db"].flush()
            return payload
        fields = {
            "project": {"key": self.project_key},
            "summary": kwargs["summary"],
            "description": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": kwargs["description"]}],
                    }
                ],
            },
            "issuetype": {"name": "Task"},
            "priority": {"name": kwargs["priority"].capitalize()},
            "labels": [self._label(kwargs["idempotency_key"])],
        }
        data = await self._request("POST", "/rest/api/3/issue", json={"fields": fields})
        ticket = await self._request("GET", f"/rest/api/3/issue/{data['key']}")
        payload = self._payload(ticket)
        projection = ServiceTicket(
            knowledge_base_id=kwargs["knowledge_base_id"],
                requester_id=kwargs["requester_id"],
            ticket_key=payload["key"],
            summary=payload["summary"],
            description=str(payload["description"]),
            priority=payload["priority"],
            status=payload["status"],
            idempotency_key=kwargs["idempotency_key"],
            provider="jira",
            provider_payload={
                "external_key": payload["key"],
                "idempotency_label": self._label(kwargs["idempotency_key"]),
            },
        )
        kwargs["db"].add(projection)
        await kwargs["db"].flush()
        return payload

    async def update_ticket(self, **kwargs: Any) -> dict[str, Any]:
        ticket_key = kwargs["ticket_key"]
        async with isolated_read_session(kwargs["db"]) as read_db:
            projection = await read_db.scalar(
                select(ServiceTicket).where(
                    ServiceTicket.knowledge_base_id == kwargs["knowledge_base_id"],
                    ServiceTicket.ticket_key == ticket_key,
                    ServiceTicket.provider == "jira",
                )
            )
            projection_id = projection.id if projection is not None else None
        if projection_id is None:
            raise TicketAdapterError("ticket_not_found")
        reconciled = await self.reconcile_write(
            db=kwargs["db"],
            knowledge_base_id=kwargs["knowledge_base_id"],
            operation="update_ticket",
            arguments={
                "ticket_key": ticket_key,
                "status": kwargs.get("status"),
                "comment": kwargs.get("comment"),
            },
            idempotency_key=kwargs["idempotency_key"],
            external_id=ticket_key,
        )
        if reconciled.state == "succeeded" and reconciled.ticket is not None:
            return reconciled.ticket
        if reconciled.state == "indeterminate":
            # A missing comment property after a timeout can mean that Jira
            # accepted the comment but the marker write never completed. Do
            # not turn that uncertainty into a duplicate external write.
            raise TicketAdapterError(
                f"jira_update_reconciliation_indeterminate:{reconciled.note}"
            )
        if kwargs.get("status"):
            transitions = await self._request(
                "GET", f"/rest/api/3/issue/{ticket_key}/transitions"
            )
            transition = next(
                (
                    item
                    for item in transitions.get("transitions", [])
                    if str((item.get("to") or {}).get("name") or "").lower()
                    == str(kwargs["status"]).lower()
                ),
                None,
            )
            if transition is None:
                raise TicketAdapterError("jira_transition_unavailable")
            await self._request(
                "POST",
                f"/rest/api/3/issue/{ticket_key}/transitions",
                json={"transition": {"id": transition["id"]}},
            )
        if kwargs.get("comment"):
            created_comment = await self._request(
                "POST",
                f"/rest/api/3/issue/{ticket_key}/comment",
                json={"body": kwargs["comment"]},
            )
            comment_id = str(created_comment.get("id") or "")
            if not comment_id:
                raise TicketAdapterError("jira_comment_id_missing")
            await self._request(
                "PUT",
                f"/rest/api/3/issue/{ticket_key}/comment/{comment_id}/properties/ekc-idempotency",
                json={"key": kwargs["idempotency_key"]},
                expect_json=False,
            )
        ticket = await self._request("GET", f"/rest/api/3/issue/{ticket_key}")
        payload = self._payload(ticket)
        projection = await kwargs["db"].get(ServiceTicket, projection_id)
        if projection is None:
            raise TicketAdapterError("ticket_projection_missing")
        projection.status = payload["status"]
        projection.priority = payload["priority"]
        projection.provider_payload = {
            **(projection.provider_payload or {}),
            "last_update_idempotency_key": kwargs["idempotency_key"],
        }
        return payload

    async def reconcile_write(
        self,
        *,
        db: AsyncSession,
        knowledge_base_id: uuid.UUID,
        operation: str,
        arguments: dict[str, Any],
        idempotency_key: str,
        external_id: str | None,
    ) -> WriteReconciliation:
        try:
            if operation == "create_ticket":
                issue = await self._find_by_label(idempotency_key)
                return (
                    WriteReconciliation("succeeded", self._payload(issue), "jira_label_match")
                    if issue is not None
                    else WriteReconciliation("not_found", note="jira_create_label_absent")
                )
            ticket_key = str(external_id or arguments.get("ticket_key") or "")
            if not ticket_key:
                return WriteReconciliation("indeterminate", note="jira_ticket_key_missing")
            issue = await self._request("GET", f"/rest/api/3/issue/{ticket_key}", retry_safe=True)
            payload = self._payload(issue)
            desired_status = arguments.get("status")
            if desired_status and payload["status"].casefold() != str(desired_status).casefold():
                return WriteReconciliation("not_found", note="jira_status_not_applied")
            desired_comment = arguments.get("comment")
            if desired_comment:
                # 分页拉全:繁忙工单(>100 条评论)不得因单页截断而永久 indeterminate。
                comment_rows: list[dict] = []
                start_at = 0
                for _page in range(50):  # 上限 5000 条,防御异常 total 导致的死循环
                    comments = await self._request(
                        "GET",
                        f"/rest/api/3/issue/{ticket_key}/comment"
                        f"?expand=properties&maxResults=100&startAt={start_at}",
                        retry_safe=True,
                    )
                    rows = comments.get("comments")
                    if not isinstance(rows, list) or not all(
                        isinstance(comment, dict) for comment in rows
                    ):
                        return WriteReconciliation("indeterminate", note="jira_comments_invalid")
                    comment_rows.extend(rows)
                    total = comments.get("total")
                    if not rows or not isinstance(total, int) or len(comment_rows) >= total:
                        break
                    start_at = len(comment_rows)
                else:
                    return WriteReconciliation("indeterminate", note="jira_comments_truncated")

                def marker_matches(property_value: Any) -> bool:
                    if not isinstance(property_value, dict):
                        return False
                    if str(property_value.get("key") or "") != "ekc-idempotency":
                        return False
                    value = property_value.get("value")
                    if isinstance(value, dict):
                        value = value.get("key")
                    return str(value or "") == idempotency_key

                def has_any_marker(comment: dict) -> bool:
                    return any(
                        isinstance(prop, dict)
                        and str(prop.get("key") or "") == "ekc-idempotency"
                        for prop in (comment.get("properties") or [])
                    )

                marker_found = any(
                    any(marker_matches(prop) for prop in (comment.get("properties") or []))
                    for comment in comment_rows
                )
                if not marker_found:
                    for comment in comment_rows:
                        body = self._comment_body_text(comment.get("body"))
                        if body is None:
                            return WriteReconciliation(
                                "indeterminate", note="jira_comment_body_unreadable"
                            )
                        if body.strip() != str(desired_comment).strip():
                            continue
                        # 带其他 run 幂等标记的同文评论可确定不是本次写入(如两个
                        # run 都评论"已处理"),不得永久阻塞本次合法审批的写入。
                        # 只有完全无标记的同文评论才是真不确定:可能是我们的评论
                        # 已落、marker 写入失败。
                        if not has_any_marker(comment):
                            return WriteReconciliation(
                                "indeterminate", note="jira_comment_unmarked_match"
                            )
                    return WriteReconciliation("not_found", note="jira_comment_marker_absent")
            return WriteReconciliation("succeeded", payload, "jira_update_reconciled")
        except TicketAdapterError as exc:
            if str(exc) == "jira_http_404":
                return WriteReconciliation("not_found", note="jira_resource_absent")
            return WriteReconciliation("indeterminate", note=str(exc))


def get_ticket_adapter() -> TicketAdapter:
    if settings.ticket_provider == "jira":
        return JiraTicketAdapter(
            base_url=settings.jira_base_url,
            api_token=settings.jira_api_token,
            email=settings.jira_email,
            project_key=settings.jira_project_key,
        )
    if settings.ticket_provider == "local":
        return LocalTicketAdapter()
    raise TicketAdapterError("unsupported_ticket_provider")
