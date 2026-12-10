import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.models.agent import AgentRun, AgentStep, Approval, ExternalWriteOperation
from app.services.external_write_service import (
    ExternalWriteReconciliationError,
    canonical_request_hash,
    mark_indeterminate,
    reconcile_external_write,
)
from app.services.ticket_service import JiraTicketAdapter, TicketAdapterError, WriteReconciliation


class _Session:
    def __init__(self, *, max_sequence: int = 1) -> None:
        self.max_sequence = max_sequence
        self.added: list[object] = []

    def add(self, item: object) -> None:
        self.added.append(item)

    async def flush(self) -> None:
        for item in self.added:
            if getattr(item, "id", None) is None:
                setattr(item, "id", uuid.uuid4())

    async def scalar(self, statement):
        return self.max_sequence

    async def scalars(self, statement):
        return []


class _ReconcileOnlyAdapter:
    def __init__(self, outcome: WriteReconciliation) -> None:
        self.outcome = outcome
        self.calls = 0

    async def reconcile_write(self, **kwargs) -> WriteReconciliation:
        self.calls += 1
        return self.outcome


class _ProjectionSession:
    async def scalar(self, statement):
        return SimpleNamespace(id=uuid.uuid4())


def _operation_fixture() -> tuple[
    AgentRun, AgentStep, Approval, ExternalWriteOperation, dict[str, str]
]:
    run_id = uuid.uuid4()
    step_id = uuid.uuid4()
    approval_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    arguments = {"summary": "VPN outage", "description": "Cannot connect"}
    run = AgentRun(
        id=run_id,
        knowledge_base_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_id=actor_id,
        input="Create a ticket",
        status="failed",
        trace_id="external-write-test",
        result={},
        steps=[],
        approvals=[],
    )
    step = AgentStep(
        id=step_id,
        agent_run_id=run_id,
        sequence=1,
        tool_name="create_ticket",
        status="failed",
        execution_payload="encrypted-payload",
        arguments=arguments,
        result={},
        error="tool_timeout",
    )
    approval = Approval(
        id=approval_id,
        agent_run_id=run_id,
        agent_step_id=step_id,
        requester_id=actor_id,
        status="failed",
        idempotency_key="a" * 64,
    )
    operation = ExternalWriteOperation(
        id=uuid.uuid4(),
        agent_run_id=run_id,
        agent_step_id=step_id,
        approval_id=approval_id,
        provider="jira",
        operation="create_ticket",
        status="indeterminate",
        request_hash=canonical_request_hash(arguments),
        idempotency_key=approval.idempotency_key,
        result={},
    )
    return run, step, approval, operation, arguments


class ExternalWriteOperationsTest(unittest.IsolatedAsyncioTestCase):
    def test_request_hash_is_order_independent(self) -> None:
        self.assertEqual(
            canonical_request_hash({"summary": "VPN", "priority": "high"}),
            canonical_request_hash({"priority": "high", "summary": "VPN"}),
        )

    def test_indeterminate_metric_counts_only_the_initial_transition(self) -> None:
        _, _, _, operation, _ = _operation_fixture()
        operation.status = "inflight"

        with patch(
            "app.services.external_write_service.observe_external_write_indeterminate"
        ) as observe:
            mark_indeterminate(operation, note="tool_timeout")
            mark_indeterminate(operation, note="reconciliation_unavailable")

        observe.assert_called_once_with(tool="create_ticket")
        self.assertEqual("indeterminate", operation.status)
        self.assertEqual("reconciliation_unavailable", operation.reconciliation_note)

    async def test_successful_reconciliation_never_executes_a_new_write(self) -> None:
        run, step, approval, operation, arguments = _operation_fixture()
        adapter = _ReconcileOnlyAdapter(
            WriteReconciliation("succeeded", {"key": "IT-1", "status": "open"}, "label_match")
        )

        result, replacement = await reconcile_external_write(
            _Session(),
            operation=operation,
            run=run,
            step=step,
            approval=approval,
            execution_arguments=arguments,
            adapter=adapter,
        )

        self.assertEqual("succeeded", result.state)
        self.assertIsNone(replacement)
        self.assertEqual(1, adapter.calls)
        self.assertEqual("reconciled", operation.status)
        self.assertEqual("approved", approval.status)
        self.assertEqual("completed", step.status)
        self.assertEqual("failed", run.status)
        self.assertEqual("external_write_reconciled", run.error)

    async def test_not_found_creates_a_fresh_step_and_human_approval(self) -> None:
        run, step, approval, operation, arguments = _operation_fixture()
        approval.approver_id = uuid.uuid4()
        approval.self_approval = False
        session = _Session(max_sequence=4)
        adapter = _ReconcileOnlyAdapter(WriteReconciliation("not_found", note="label_absent"))

        result, replacement = await reconcile_external_write(
            session,
            operation=operation,
            run=run,
            step=step,
            approval=approval,
            execution_arguments=arguments,
            adapter=adapter,
        )

        replacement_step = next(item for item in session.added if isinstance(item, AgentStep))
        replacement_operation = next(
            item for item in session.added if isinstance(item, ExternalWriteOperation)
        )
        self.assertEqual("not_found", result.state)
        self.assertIsNotNone(replacement)
        self.assertEqual("awaiting_approval", run.status)
        self.assertEqual("failed", approval.status)
        self.assertEqual("failed", step.status)
        self.assertIsNone(step.execution_payload)
        self.assertEqual(5, replacement_step.sequence)
        self.assertEqual("awaiting_approval", replacement_step.status)
        self.assertEqual("encrypted-payload", replacement_step.execution_payload)
        self.assertNotEqual(step.id, replacement_step.id)
        self.assertEqual(replacement_step.id, replacement.agent_step_id)
        self.assertEqual("prepared", replacement_operation.status)
        self.assertEqual(replacement.id, replacement_operation.approval_id)
        self.assertNotEqual(operation.idempotency_key, replacement.idempotency_key)
        self.assertEqual(approval.approver_id, replacement.approver_id)
        self.assertFalse(replacement.self_approval)
        self.assertGreater(replacement.expires_at, datetime.now(timezone.utc))
        self.assertEqual(1, adapter.calls)

    async def test_payload_hash_mismatch_fails_before_reconciliation_query(self) -> None:
        run, step, approval, operation, _ = _operation_fixture()
        adapter = _ReconcileOnlyAdapter(WriteReconciliation("not_found"))

        with self.assertRaisesRegex(
            ExternalWriteReconciliationError, "external_write_payload_integrity_failed"
        ):
            await reconcile_external_write(
                _Session(),
                operation=operation,
                run=run,
                step=step,
                approval=approval,
                execution_arguments={"summary": "tampered"},
                adapter=adapter,
            )

        self.assertEqual(0, adapter.calls)

    async def test_queue_approval_hashes_raw_payload_so_reconciliation_passes(self) -> None:
        """脱敏会改写参数（如邮箱）；台账哈希必须与解密后的原始载荷同源。"""
        from app.agent.tools import sanitize_tool_data
        from app.services import agent_run_service as ars

        raw_arguments = {
            "summary": "VPN outage",
            "description": "user bob@corp.com cannot log in",
        }
        self.assertNotEqual(sanitize_tool_data(raw_arguments), raw_arguments)

        run, step, approval_fixture, _, _ = _operation_fixture()
        step.arguments = sanitize_tool_data(raw_arguments)
        step.execution_payload = ars._seal_execution_payload(raw_arguments)
        session = _Session()

        with patch.object(ars, "_record", new=AsyncMock()):
            approval = await ars._queue_approval(
                session,
                run=run,
                step=step,
                actor_id=approval_fixture.requester_id,
                idempotency_key="e" * 64,
            )

        operation = next(
            item for item in session.added if isinstance(item, ExternalWriteOperation)
        )
        self.assertEqual(canonical_request_hash(raw_arguments), operation.request_hash)

        operation.status = "indeterminate"
        adapter = _ReconcileOnlyAdapter(
            WriteReconciliation("succeeded", {"key": "IT-9", "status": "open"}, "label_match")
        )
        result, _ = await reconcile_external_write(
            _Session(),
            operation=operation,
            run=run,
            step=step,
            approval=approval,
            execution_arguments=ars.open_execution_payload_for_reconciliation(
                step.execution_payload
            ),
            adapter=adapter,
        )
        self.assertEqual("succeeded", result.state)
        self.assertEqual(1, adapter.calls)

    async def test_queue_approval_rejects_unavailable_raw_payload_without_ledger(self) -> None:
        from app.services import agent_run_service as ars

        run, step, approval_fixture, _, _ = _operation_fixture()
        step.execution_payload = "invalid-encrypted-payload"
        session = _Session()

        with patch.object(ars, "_record", new=AsyncMock()):
            with self.assertRaisesRegex(ars.AgentRunError, "approval_payload_expired"):
                await ars._queue_approval(
                    session,
                    run=run,
                    step=step,
                    actor_id=approval_fixture.requester_id,
                    idempotency_key="p" * 64,
                )

        self.assertFalse(
            any(isinstance(item, (Approval, ExternalWriteOperation)) for item in session.added)
        )
        self.assertNotEqual("awaiting_approval", step.status)

    async def test_jira_create_reconciliation_uses_stable_idempotency_label(self) -> None:
        adapter = JiraTicketAdapter(
            base_url="https://jira.example.test",
            api_token="test-token",
            email="ops@example.test",
            project_key="IT",
        )
        issue = {
            "key": "IT-42",
            "fields": {
                "summary": "VPN outage",
                "priority": {"name": "High"},
                "status": {"name": "Open"},
            },
        }
        with patch.object(adapter, "_find_by_label", new=AsyncMock(return_value=issue)) as find:
            reconciliation = await adapter.reconcile_write(
                db=object(),
                knowledge_base_id=uuid.uuid4(),
                operation="create_ticket",
                arguments={"summary": "VPN outage"},
                idempotency_key="a" * 64,
                external_id=None,
            )

        find.assert_awaited_once_with("a" * 64)
        self.assertEqual("succeeded", reconciliation.state)
        self.assertEqual("IT-42", reconciliation.ticket["key"])
        self.assertEqual("ekc-idem-" + "a" * 64, adapter._label("a" * 64))

    async def test_jira_comment_reconciliation_requires_the_comment_property_marker(self) -> None:
        adapter = JiraTicketAdapter(
            base_url="https://jira.example.test",
            api_token="test-token",
            email="ops@example.test",
            project_key="IT",
        )
        key = "b" * 64
        issue = {
            "key": "IT-42",
            "fields": {"summary": "VPN outage", "priority": {}, "status": {"name": "Open"}},
        }
        comments = {
            "comments": [
                {"properties": [{"key": "ekc-idempotency", "value": {"key": key}}]}
            ]
        }
        with patch.object(adapter, "_request", new=AsyncMock(side_effect=[issue, comments])) as request:
            reconciliation = await adapter.reconcile_write(
                db=object(),
                knowledge_base_id=uuid.uuid4(),
                operation="update_ticket",
                arguments={"ticket_key": "IT-42", "comment": "Investigating", "status": "open"},
                idempotency_key=key,
                external_id="IT-42",
            )

        self.assertEqual("succeeded", reconciliation.state)
        self.assertEqual("jira_update_reconciled", reconciliation.note)
        self.assertEqual(2, request.await_count)

    async def test_jira_unmarked_matching_comment_remains_indeterminate(self) -> None:
        adapter = JiraTicketAdapter(
            base_url="https://jira.example.test",
            api_token="test-token",
            email="ops@example.test",
            project_key="IT",
        )
        issue = {
            "key": "IT-42",
            "fields": {"summary": "VPN outage", "priority": {}, "status": {"name": "Open"}},
        }
        comments = {
            "comments": [
                {
                    "body": {
                        "type": "doc",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"type": "text", "text": "Investigating"}],
                            }
                        ],
                    },
                    "properties": [],
                }
            ]
        }
        with patch.object(adapter, "_request", new=AsyncMock(side_effect=[issue, comments])):
            reconciliation = await adapter.reconcile_write(
                db=object(),
                knowledge_base_id=uuid.uuid4(),
                operation="update_ticket",
                arguments={"ticket_key": "IT-42", "comment": "Investigating", "status": "open"},
                idempotency_key="c" * 64,
                external_id="IT-42",
            )

        self.assertEqual("indeterminate", reconciliation.state)
        self.assertEqual("jira_comment_unmarked_match", reconciliation.note)

    async def test_jira_matching_comment_from_another_run_does_not_block(self) -> None:
        """M4 回归:带其他 run 幂等标记的同文评论确定不是本次写入,放行。"""
        adapter = JiraTicketAdapter(
            base_url="https://jira.example.test",
            api_token="test-token",
            email="ops@example.test",
            project_key="IT",
        )
        issue = {
            "key": "IT-42",
            "fields": {"summary": "VPN outage", "priority": {}, "status": {"name": "Open"}},
        }
        comments = {
            "total": 1,
            "comments": [
                {
                    "body": {
                        "type": "doc",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"type": "text", "text": "Investigating"}],
                            }
                        ],
                    },
                    "properties": [
                        {"key": "ekc-idempotency", "value": {"key": "other-run-" + "f" * 50}}
                    ],
                }
            ],
        }
        with patch.object(adapter, "_request", new=AsyncMock(side_effect=[issue, comments])):
            reconciliation = await adapter.reconcile_write(
                db=object(),
                knowledge_base_id=uuid.uuid4(),
                operation="update_ticket",
                arguments={"ticket_key": "IT-42", "comment": "Investigating", "status": "open"},
                idempotency_key="c" * 64,
                external_id="IT-42",
            )

        self.assertEqual("not_found", reconciliation.state)
        self.assertEqual("jira_comment_marker_absent", reconciliation.note)

    async def test_jira_reconciliation_paginates_busy_tickets_instead_of_failing(self) -> None:
        """M4 回归:评论超过单页(100 条)时分页拉全,不再永久 indeterminate。"""
        adapter = JiraTicketAdapter(
            base_url="https://jira.example.test",
            api_token="test-token",
            email="ops@example.test",
            project_key="IT",
        )
        key = "b" * 64
        issue = {
            "key": "IT-42",
            "fields": {"summary": "VPN outage", "priority": {}, "status": {"name": "Open"}},
        }
        filler = {"body": {"type": "doc", "content": []}, "properties": []}
        page1 = {"total": 101, "comments": [dict(filler) for _ in range(100)]}
        page2 = {
            "total": 101,
            "comments": [{"properties": [{"key": "ekc-idempotency", "value": {"key": key}}]}],
        }
        with patch.object(
            adapter, "_request", new=AsyncMock(side_effect=[issue, page1, page2])
        ) as request:
            reconciliation = await adapter.reconcile_write(
                db=object(),
                knowledge_base_id=uuid.uuid4(),
                operation="update_ticket",
                arguments={"ticket_key": "IT-42", "comment": "Investigating", "status": "open"},
                idempotency_key=key,
                external_id="IT-42",
            )

        self.assertEqual("succeeded", reconciliation.state)
        self.assertEqual(3, request.await_count)
        self.assertIn("startAt=100", request.await_args_list[2].args[1])

    async def test_jira_refuses_to_write_when_preflight_reconciliation_is_indeterminate(self) -> None:
        adapter = JiraTicketAdapter(
            base_url="https://jira.example.test",
            api_token="test-token",
            email="ops@example.test",
            project_key="IT",
        )
        with (
            patch.object(
                adapter,
                "reconcile_write",
                new=AsyncMock(
                    return_value=WriteReconciliation(
                        "indeterminate", note="jira_comment_unmarked_match"
                    )
                ),
            ),
            patch.object(adapter, "_request", new=AsyncMock()) as request,
        ):
            with self.assertRaisesRegex(
                TicketAdapterError, "jira_update_reconciliation_indeterminate"
            ):
                await adapter.update_ticket(
                    db=_ProjectionSession(),
                    knowledge_base_id=uuid.uuid4(),
                    ticket_key="IT-42",
                    status="open",
                    comment="Investigating",
                    idempotency_key="d" * 64,
                )

        request.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
