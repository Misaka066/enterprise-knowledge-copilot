"""测试审批真复核、TTL 与预算复核（finding-01/02/07）。

用 simulated 执行模式走完整复核状态机（复用 _complete_simulated_approval），
避免依赖外部写账本与加密 payload；预算复核单独测 coordinator 层。
"""
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.models.agent import AgentRun, AgentStep, Approval, ExternalWriteOperation
from app.models.permission import Permission
from app.services.agent_run_service import (
    AgentRunCoordinator,
    AgentRunDependencies,
    AgentRunError,
    approve_agent_run,
    cleanup_expired_approvals,
    _queue_approval,
)
from app.observability.budget import ModelBudgetExceededError
from decimal import Decimal
from datetime import date


class _Db:
    """Minimal in-memory session exposing scalar/scalars for lookups."""

    def __init__(self, permissions: list[Permission] | None = None) -> None:
        self.permissions = permissions or []
        self.commits = 0
        self.objects: dict[tuple[type, uuid.UUID], object] = {}

    def add(self, item: object) -> None:
        if getattr(item, "id", None) is None:
            setattr(item, "id", uuid.uuid4())
        self.objects[(type(item), item.id)] = item

    async def flush(self) -> None:
        return None

    async def get(self, model: type, item_id: uuid.UUID):
        return self.objects.get((model, item_id))

    async def scalar(self, statement):
        model = statement.column_descriptions[0]["entity"]
        return next(
            (item for (item_type, _), item in self.objects.items() if item_type is model),
            None,
        )

    async def scalars(self, statement):
        model = statement.column_descriptions[0]["entity"]
        if model is Permission:
            return [p.user_id for p in self.permissions]
        return [
            item
            for (item_type, _), item in self.objects.items()
            if item_type is model
        ]

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


def _run(requester_id: uuid.UUID) -> AgentRun:
    return AgentRun(
        id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_id=requester_id,
        input="创建 VPN 工单",
        status="awaiting_approval",
        trace_id="trace-review",
        execution_mode="simulated",
        result={},
        steps=[],
        approvals=[],
    )


def _approval(
    requester_id: uuid.UUID,
    *,
    approver_id: uuid.UUID | None,
    self_approval: bool = False,
    expires_at=None,
    status: str = "pending",
    run_id: uuid.UUID | None = None,
) -> Approval:
    step = AgentStep(
        id=uuid.uuid4(), agent_run_id=run_id or uuid.uuid4(), sequence=1,
        tool_name="create_ticket", status="awaiting_approval",
        execution_payload=None, arguments={}, result={},
    )
    approval = Approval(
        id=uuid.uuid4(),
        agent_run_id=run_id or uuid.uuid4(),
        agent_step_id=step.id,
        requester_id=requester_id,
        approver_id=approver_id,
        self_approval=self_approval,
        expires_at=expires_at,
        status=status,
        idempotency_key="k" * 64,
    )
    approval.step = step
    return approval


class ApprovalRealReviewTest(unittest.IsolatedAsyncioTestCase):
    def _setup(
        self,
        requester: uuid.UUID,
        *,
        approver_id: uuid.UUID | None,
        self_approval: bool = False,
        expires_at=None,
    ) -> tuple[_Db, AgentRun, Approval]:
        db = _Db()
        run = _run(requester)
        approval = _approval(
            requester,
            approver_id=approver_id,
            self_approval=self_approval,
            expires_at=expires_at,
            run_id=run.id,
        )
        run.approvals = [approval]
        run.steps = [approval.step]
        step = approval.step
        step.agent_run_id = run.id
        approval.run = run
        db.add(run)
        db.add(approval)
        db.add(step)
        return db, run, approval

    async def test_requester_cannot_approve_when_an_approver_is_assigned(self) -> None:
        requester = uuid.uuid4()
        approver = uuid.uuid4()
        db, run, approval = self._setup(
            requester, approver_id=approver, self_approval=False
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            with self.assertRaises(PermissionError):
                await approve_agent_run(
                    db, run_id=run.id, approval_id=approval.id,
                    actor_id=requester, decision="approved",
                )

    async def test_assigned_approver_can_approve(self) -> None:
        requester = uuid.uuid4()
        approver = uuid.uuid4()
        db, run, approval = self._setup(
            requester, approver_id=approver, self_approval=False
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            completed = await approve_agent_run(
                db, run_id=run.id, approval_id=approval.id,
                actor_id=approver, decision="approved",
            )
        self.assertEqual("completed", completed.status)
        self.assertEqual("approved", approval.status)

    async def test_self_approval_exempts_single_owner_kb(self) -> None:
        requester = uuid.uuid4()
        db, run, approval = self._setup(
            requester, approver_id=requester, self_approval=True
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            completed = await approve_agent_run(
                db, run_id=run.id, approval_id=approval.id,
                actor_id=requester, decision="approved",
            )
        self.assertEqual("completed", completed.status)

    async def test_orphan_kb_nonowner_cannot_self_approve(self) -> None:
        """REV-002: orphan KB（无 owner 行）下非 owner 发起人不得自审。

        _resolve_approver 对"发起人非 owner 且无其他 owner"返回 None，_queue_approval
        不得回退成 self_approval=True——否则 write 权限用户即可自审自己的写，绕过真复核。
        该审批只能由平台 admin 兜底决策。
        """
        requester = uuid.uuid4()
        # 无任何 owner 权限：_resolve_approver 返回 (None, False)
        db, run, approval = self._setup(
            requester, approver_id=requester, self_approval=False
        )
        # 模拟 orphan KB 语义：approver_id 落回发起人但 self_approval=False
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            with self.assertRaises(PermissionError):
                await approve_agent_run(
                    db, run_id=run.id, approval_id=approval.id,
                    actor_id=requester, decision="approved",
                )
        # admin 兜底仍可决策
        admin = uuid.uuid4()
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            completed = await approve_agent_run(
                db, run_id=run.id, approval_id=approval.id,
                actor_id=admin, decision="approved", actor_is_admin=True,
            )
        self.assertEqual("completed", completed.status)

    async def test_unassigned_non_self_approval_requester_cannot_approve(self) -> None:
        requester = uuid.uuid4()
        db, run, approval = self._setup(
            requester, approver_id=None, self_approval=False
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            with self.assertRaises(PermissionError):
                await approve_agent_run(
                    db,
                    run_id=run.id,
                    approval_id=approval.id,
                    actor_id=requester,
                    decision="approved",
                )
        self.assertEqual("pending", approval.status)
        self.assertEqual("awaiting_approval", run.status)
        admin = uuid.uuid4()
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            completed = await approve_agent_run(
                db,
                run_id=run.id,
                approval_id=approval.id,
                actor_id=admin,
                decision="approved",
                actor_is_admin=True,
            )
        self.assertEqual("completed", completed.status)
        self.assertEqual("approved", approval.status)

    async def test_demo_queue_assigns_platform_admin(self) -> None:
        requester = uuid.uuid4()
        admin = uuid.uuid4()
        run = _run(requester)
        run.execution_mode = "simulated"
        step = AgentStep(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            sequence=1,
            tool_name="create_ticket",
            status="planned",
            execution_payload=None,
            arguments={"summary": "VPN"},
            result={},
        )
        db = _Db()
        db.add(run)
        db.add(step)
        with (
            patch(
                "app.services.agent_run_service._resolve_demo_approver",
                new=AsyncMock(return_value=admin),
            ),
            patch("app.services.agent_run_service._record", new=AsyncMock()),
        ):
            approval = await _queue_approval(
                db,
                run=run,
                step=step,
                actor_id=requester,
                idempotency_key="o" * 64,
            )
        self.assertEqual(admin, approval.approver_id)
        self.assertFalse(approval.self_approval)

    async def test_demo_queue_fails_closed_without_platform_admin(self) -> None:
        requester = uuid.uuid4()
        run = _run(requester)
        step = AgentStep(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            sequence=1,
            tool_name="create_ticket",
            status="planned",
            execution_payload=None,
            arguments={"summary": "VPN"},
            result={},
        )
        db = _Db()
        db.add(run)
        db.add(step)
        with patch(
            "app.services.agent_run_service._resolve_demo_approver",
            new=AsyncMock(return_value=None),
        ):
            with self.assertRaisesRegex(
                AgentRunError, "demo_approval_reviewer_unavailable"
            ):
                await _queue_approval(
                    db,
                    run=run,
                    step=step,
                    actor_id=requester,
                    idempotency_key="u" * 64,
                )
        self.assertEqual([], run.approvals)
        self.assertEqual("planned", step.status)

    async def test_expired_approval_is_rejected_and_run_cancelled(self) -> None:
        requester = uuid.uuid4()
        db, run, approval = self._setup(
            requester,
            approver_id=requester,
            self_approval=True,
            expires_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            with self.assertRaisesRegex(AgentRunError, "approval_expired"):
                await approve_agent_run(
                    db, run_id=run.id, approval_id=approval.id,
                    actor_id=requester, decision="approved",
                )
        self.assertEqual("expired", approval.status)
        self.assertEqual("cancelled", run.status)

    async def test_cleanup_reaps_expired_pending_approvals(self) -> None:
        requester = uuid.uuid4()
        db, run, approval = self._setup(
            requester,
            approver_id=requester,
            self_approval=True,
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            result = await cleanup_expired_approvals(db)
        self.assertEqual({"expired_approvals": 1}, result)
        self.assertEqual("expired", approval.status)
        self.assertEqual("cancelled", run.status)

    async def test_reaper_reconciles_prepared_write_operation(self) -> None:
        """REV-004: reaper 收割过期审批时，把 prepared 外部写 operation 标 reconciled。

        否则每个过期审批都留一条不可对账的 prepared 记录，永久阻塞知识库删除。
        """
        requester = uuid.uuid4()
        db, run, approval = self._setup(
            requester,
            approver_id=requester,
            self_approval=True,
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        operation = ExternalWriteOperation(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            agent_step_id=approval.agent_step_id,
            approval_id=approval.id,
            provider="dev",
            operation="create_ticket",
            status="prepared",
            request_hash="h" * 64,
            idempotency_key="r" * 64,
        )
        db.add(operation)
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            result = await cleanup_expired_approvals(db)
        self.assertEqual({"expired_approvals": 1}, result)
        self.assertEqual("reconciled", operation.status)
        self.assertIsNotNone(operation.reconciled_at)
        self.assertIn("approval_reaped_expired", operation.reconciliation_note or "")

    async def test_platform_admin_can_approve_as_governance_backstop(self) -> None:
        requester = uuid.uuid4()
        admin = uuid.uuid4()
        db, run, approval = self._setup(
            requester, approver_id=uuid.uuid4(), self_approval=False
        )
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            completed = await approve_agent_run(
                db, run_id=run.id, approval_id=approval.id,
                actor_id=admin, decision="approved",
                actor_is_admin=True,
            )
        self.assertEqual("completed", completed.status)
        self.assertEqual("approved", approval.status)

    async def test_coordinator_blocks_approval_when_budget_exceeded(self) -> None:
        requester = uuid.uuid4()
        approver = uuid.uuid4()
        db, run, approval = self._setup(
            requester, approver_id=approver, self_approval=False
        )
        run.execution_mode = "normal"  # non-simulated -> budget gate active
        with patch("app.services.agent_run_service._record", new=AsyncMock()):
            coordinator = AgentRunCoordinator(
                AgentRunDependencies(
                    get_settings=AsyncMock(return_value={}),
                    resolve_settings=AsyncMock(return_value=({}, {"state": "primary"})),
                    load_memories=AsyncMock(return_value=[]),
                    planner=AsyncMock(),
                    create_record=AsyncMock(),
                    audit=AsyncMock(),
                    preflight_user_budget=AsyncMock(
                        side_effect=ModelBudgetExceededError(
                            budget_date=date(2026, 8, 7),
                            limit=Decimal("10"),
                            spent=Decimal("10"),
                            reserved=Decimal("0"),
                            requested=Decimal("1"),
                        )
                    ),
                    ticket_adapter_factory=lambda: SimpleNamespace(),
                    session_factory=lambda: None,
                )
            )
            with self.assertRaises(ModelBudgetExceededError):
                await coordinator.approve(
                    db,
                    run=run,
                    approval_id=approval.id,
                    actor_id=approver,
                    decision="approved",
                    ensure_write_access=AsyncMock(),
                )


if __name__ == "__main__":
    unittest.main()
