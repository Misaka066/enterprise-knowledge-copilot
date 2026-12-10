import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.workspaces import (
    get_ai_policy,
    list_members,
    remove_member,
    transfer_ownership,
    update_ai_policy,
    upsert_member,
    workspace_costs,
)
from app.schemas.workspace import (
    WorkspaceAiPolicyUpdate,
    WorkspaceMemberUpsert,
    WorkspaceOwnershipTransfer,
)
from app.services.workspace_service import MANAGE_ROLES


class WorkspaceSettingsAccessTest(unittest.IsolatedAsyncioTestCase):
    async def test_member_cannot_read_workspace_ai_policy(self) -> None:
        workspace_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="member")
        db = SimpleNamespace()

        with self.assertRaises(HTTPException) as raised:
            await get_ai_policy(workspace_id, user=user, db=db)

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("admin_required", raised.exception.detail["code"])

    async def test_viewer_cannot_read_workspace_costs(self) -> None:
        workspace_id = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="viewer")
        rows = SimpleNamespace(all=lambda: [])
        db = SimpleNamespace(execute=AsyncMock(return_value=rows))

        with self.assertRaises(HTTPException) as raised:
            await workspace_costs(workspace_id, user=user, db=db)

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("admin_required", raised.exception.detail["code"])
        db.execute.assert_not_awaited()

    async def test_member_management_requires_workspace_admin(self) -> None:
        workspace_id = uuid.uuid4()
        actor = SimpleNamespace(id=uuid.uuid4(), role="member")
        target = SimpleNamespace(
            id=uuid.uuid4(), email="viewer@example.com", display_name="Viewer"
        )
        member = SimpleNamespace(user_id=target.id, role="viewer")
        payload = SimpleNamespace(user_id=target.id, role="member")
        workspace = SimpleNamespace(
            id=workspace_id,
            owner_id=uuid.uuid4(),
            workspace_type="team",
        )
        db = SimpleNamespace(
            get=AsyncMock(side_effect=[workspace, target]),
            scalar=AsyncMock(return_value=member),
            commit=AsyncMock(),
        )

        with (
            patch(
                "app.api.v1.workspaces.require_workspace_role",
                new_callable=AsyncMock,
            ) as require_role,
            patch(
                "app.api.v1.workspaces.record_audit_log",
                new_callable=AsyncMock,
            ),
        ):
            await upsert_member(workspace_id, payload, user=actor, db=db)

        require_role.assert_awaited_once_with(
            db, workspace_id, actor.id, MANAGE_ROLES
        )

    async def test_workspace_owner_cannot_be_demoted_through_member_upsert(self) -> None:
        workspace_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        workspace = SimpleNamespace(
            id=workspace_id,
            owner_id=owner_id,
            workspace_type="team",
        )
        target = SimpleNamespace(
            id=owner_id,
            email="owner@example.com",
            display_name="Owner",
        )
        db = SimpleNamespace(get=AsyncMock(side_effect=[workspace, target]))

        with self.assertRaises(HTTPException) as raised:
            await upsert_member(
                workspace_id,
                SimpleNamespace(user_id=owner_id, role="admin"),
                user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                db=db,
            )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("workspace_owner_role_required", raised.exception.detail)

    async def test_second_workspace_owner_requires_a_dedicated_transfer_flow(self) -> None:
        workspace_id = uuid.uuid4()
        workspace = SimpleNamespace(
            id=workspace_id,
            owner_id=uuid.uuid4(),
            workspace_type="team",
        )
        target = SimpleNamespace(
            id=uuid.uuid4(),
            email="member@example.com",
            display_name="Member",
        )
        db = SimpleNamespace(get=AsyncMock(side_effect=[workspace, target]))

        with patch(
            "app.api.v1.workspaces.require_workspace_role",
            new_callable=AsyncMock,
        ):
            with self.assertRaises(HTTPException) as raised:
                await upsert_member(
                    workspace_id,
                    SimpleNamespace(user_id=target.id, role="owner"),
                    user=SimpleNamespace(id=workspace.owner_id, role="user"),
                    db=db,
                )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("workspace_owner_transfer_required", raised.exception.detail)

    async def test_member_can_be_added_by_email(self) -> None:
        workspace_id = uuid.uuid4()
        workspace = SimpleNamespace(
            id=workspace_id, owner_id=uuid.uuid4(), workspace_type="team"
        )
        target = SimpleNamespace(
            id=uuid.uuid4(), email="new@example.com", display_name="New"
        )
        db = SimpleNamespace(
            get=AsyncMock(side_effect=[workspace]),
            scalar=AsyncMock(side_effect=[target, None]),
            add=Mock(),
            commit=AsyncMock(),
        )

        with patch(
            "app.api.v1.workspaces.record_audit_log", new_callable=AsyncMock
        ):
            result = await upsert_member(
                workspace_id,
                WorkspaceMemberUpsert(email="new@example.com", role="member"),
                user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                db=db,
            )

        self.assertEqual(target.id, result.user_id)
        self.assertEqual("new@example.com", result.email)
        self.assertEqual("member", result.role)

    async def test_member_upsert_requires_exactly_one_target(self) -> None:
        with self.assertRaises(ValidationError):
            WorkspaceMemberUpsert(role="member")
        with self.assertRaises(ValidationError):
            WorkspaceMemberUpsert(
                user_id=uuid.uuid4(), email="a@example.com", role="member"
            )

    async def test_member_removal_requires_manage_role_for_others(self) -> None:
        workspace_id = uuid.uuid4()
        actor = SimpleNamespace(id=uuid.uuid4(), role="user")
        target_id = uuid.uuid4()
        workspace = SimpleNamespace(id=workspace_id, owner_id=uuid.uuid4())
        member = SimpleNamespace(user_id=target_id, role="member")
        db = SimpleNamespace(
            get=AsyncMock(return_value=workspace),
            scalar=AsyncMock(side_effect=[member, 0]),
            execute=AsyncMock(),
            delete=AsyncMock(),
            commit=AsyncMock(),
        )

        with (
            patch(
                "app.api.v1.workspaces.require_workspace_role",
                new_callable=AsyncMock,
            ) as require_role,
            patch(
                "app.api.v1.workspaces.record_audit_log", new_callable=AsyncMock
            ),
        ):
            await remove_member(workspace_id, target_id, user=actor, db=db)

        require_role.assert_awaited_once_with(db, workspace_id, actor.id, MANAGE_ROLES)
        db.delete.assert_awaited_once_with(member)
        db.commit.assert_awaited_once()

    async def test_member_can_leave_workspace_without_manage_role(self) -> None:
        workspace_id = uuid.uuid4()
        actor = SimpleNamespace(id=uuid.uuid4(), role="user")
        workspace = SimpleNamespace(id=workspace_id, owner_id=uuid.uuid4())
        member = SimpleNamespace(user_id=actor.id, role="member")
        db = SimpleNamespace(
            get=AsyncMock(return_value=workspace),
            scalar=AsyncMock(side_effect=[member, 0]),
            execute=AsyncMock(),
            delete=AsyncMock(),
            commit=AsyncMock(),
        )

        with (
            patch(
                "app.api.v1.workspaces.require_workspace_role",
                new_callable=AsyncMock,
            ) as require_role,
            patch(
                "app.api.v1.workspaces.record_audit_log", new_callable=AsyncMock
            ) as audit,
        ):
            await remove_member(workspace_id, actor.id, user=actor, db=db)

        require_role.assert_not_awaited()
        db.delete.assert_awaited_once_with(member)
        self.assertTrue(audit.await_args.kwargs["metadata"]["self_leave"])

    async def test_workspace_owner_cannot_be_removed(self) -> None:
        workspace_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        workspace = SimpleNamespace(id=workspace_id, owner_id=owner_id)
        member = SimpleNamespace(user_id=owner_id, role="owner")
        db = SimpleNamespace(
            get=AsyncMock(return_value=workspace),
            scalar=AsyncMock(side_effect=[member]),
        )

        with self.assertRaises(HTTPException) as raised:
            await remove_member(
                workspace_id,
                owner_id,
                user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                db=db,
            )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual(
            "workspace_owner_transfer_required", raised.exception.detail["code"]
        )

    async def test_member_removal_blocked_while_sole_kb_owner(self) -> None:
        workspace_id = uuid.uuid4()
        target_id = uuid.uuid4()
        workspace = SimpleNamespace(id=workspace_id, owner_id=uuid.uuid4())
        member = SimpleNamespace(user_id=target_id, role="member")
        db = SimpleNamespace(
            get=AsyncMock(return_value=workspace),
            scalar=AsyncMock(side_effect=[member, 1]),
            commit=AsyncMock(),
        )

        with self.assertRaises(HTTPException) as raised:
            await remove_member(
                workspace_id,
                target_id,
                user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                db=db,
            )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual(
            "workspace_member_kb_owner_transfer_required",
            raised.exception.detail["code"],
        )
        db.commit.assert_not_awaited()

    async def test_ownership_transfer_updates_owner_and_both_member_roles(self) -> None:
        from datetime import datetime, timezone

        workspace_id = uuid.uuid4()
        old_owner = SimpleNamespace(id=uuid.uuid4(), role="user")
        target = SimpleNamespace(id=uuid.uuid4())
        workspace = SimpleNamespace(
            id=workspace_id,
            name="团队工作区",
            owner_id=old_owner.id,
            workspace_type="team",
            created_at=datetime.now(timezone.utc),
        )
        target_member = SimpleNamespace(user_id=target.id, role="member")
        old_owner_member = SimpleNamespace(user_id=old_owner.id, role="owner")
        db = SimpleNamespace(
            get=AsyncMock(side_effect=[workspace, target]),
            scalar=AsyncMock(side_effect=[target_member, old_owner_member]),
            commit=AsyncMock(),
        )

        with patch(
            "app.api.v1.workspaces.record_audit_log", new_callable=AsyncMock
        ) as audit:
            result = await transfer_ownership(
                workspace_id,
                WorkspaceOwnershipTransfer(user_id=target.id),
                user=old_owner,
                db=db,
            )

        self.assertEqual(target.id, workspace.owner_id)
        self.assertEqual("owner", target_member.role)
        self.assertEqual("admin", old_owner_member.role)
        self.assertEqual("admin", result["current_user_role"])
        self.assertEqual("team", result["workspace_type"])
        self.assertEqual(
            "workspace.ownership_transferred", audit.await_args.kwargs["action"]
        )
        db.commit.assert_awaited_once()

    async def test_personal_workspace_ownership_transfer_is_rejected_without_side_effects(self) -> None:
        workspace_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        workspace = SimpleNamespace(
            id=workspace_id,
            owner_id=owner_id,
            workspace_type="personal",
        )
        db = SimpleNamespace(
            get=AsyncMock(return_value=workspace),
            scalar=AsyncMock(),
            commit=AsyncMock(),
        )

        with patch(
            "app.api.v1.workspaces.record_audit_log", new_callable=AsyncMock
        ) as audit:
            with self.assertRaises(HTTPException) as raised:
                await transfer_ownership(
                    workspace_id,
                    WorkspaceOwnershipTransfer(user_id=uuid.uuid4()),
                    user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                    db=db,
                )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual(
            "personal_workspace_ownership_transfer_forbidden",
            raised.exception.detail["code"],
        )
        self.assertEqual(owner_id, workspace.owner_id)
        self.assertEqual(1, db.get.await_count)
        db.scalar.assert_not_awaited()
        db.commit.assert_not_awaited()
        audit.assert_not_awaited()

    async def test_ownership_transfer_requires_owner_or_platform_admin(self) -> None:
        workspace_id = uuid.uuid4()
        workspace = SimpleNamespace(
            id=workspace_id, owner_id=uuid.uuid4(), workspace_type="team"
        )
        db = SimpleNamespace(get=AsyncMock(return_value=workspace))

        with self.assertRaises(HTTPException) as raised:
            await transfer_ownership(
                workspace_id,
                WorkspaceOwnershipTransfer(user_id=uuid.uuid4()),
                user=SimpleNamespace(id=uuid.uuid4(), role="user"),
                db=db,
            )

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("workspace_owner_required", raised.exception.detail["code"])

    async def test_ownership_transfer_requires_target_membership(self) -> None:
        workspace_id = uuid.uuid4()
        owner = SimpleNamespace(id=uuid.uuid4(), role="user")
        target = SimpleNamespace(id=uuid.uuid4())
        workspace = SimpleNamespace(
            id=workspace_id, owner_id=owner.id, workspace_type="team"
        )
        db = SimpleNamespace(
            get=AsyncMock(side_effect=[workspace, target]),
            scalar=AsyncMock(side_effect=[None]),
        )

        with self.assertRaises(HTTPException) as raised:
            await transfer_ownership(
                workspace_id,
                WorkspaceOwnershipTransfer(user_id=target.id),
                user=owner,
                db=db,
            )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual(
            "workspace_membership_required", raised.exception.detail["code"]
        )

    async def test_workspace_member_list_contains_user_display_fields(self) -> None:
        workspace_id = uuid.uuid4()
        member = SimpleNamespace(user_id=uuid.uuid4(), role="member")
        target = SimpleNamespace(
            id=member.user_id, email="member@example.com", display_name="Member"
        )
        rows = SimpleNamespace(all=lambda: [(member, target)])
        db = SimpleNamespace(execute=AsyncMock(return_value=rows))

        result = await list_members(
            workspace_id,
            user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
            db=db,
        )

        self.assertEqual("member@example.com", result[0].email)
        self.assertEqual("Member", result[0].display_name)

    async def test_demo_cannot_list_workspace_members(self) -> None:
        db = SimpleNamespace(execute=AsyncMock())

        with self.assertRaises(HTTPException) as raised:
            await list_members(
                uuid.uuid4(),
                user=SimpleNamespace(id=uuid.uuid4(), role="viewer", is_demo=True),
                db=db,
            )

        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("demo_capability_denied", raised.exception.detail["code"])
        db.execute.assert_not_awaited()

    async def test_untested_connection_cannot_be_assigned_to_workspace(self) -> None:
        workspace_id = uuid.uuid4()
        connection_id = uuid.uuid4()
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        policy = SimpleNamespace(
            daily_budget=0,
            soft_threshold_percent=80,
            hard_threshold_percent=120,
            primary_model="",
            fallback_model="",
        )
        connection = SimpleNamespace(capabilities=["llm"], status="untested")
        db = SimpleNamespace(get=AsyncMock(return_value=connection))

        with patch(
            "app.services.workspace_ai_policy.get_workspace_policy",
            new=AsyncMock(return_value=policy),
        ):
            with self.assertRaises(HTTPException) as raised:
                await update_ai_policy(
                    workspace_id,
                    WorkspaceAiPolicyUpdate(
                        primary_connection_id=connection_id,
                        primary_model="model-a",
                    ),
                    user=actor,
                    db=db,
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual("provider_connection_not_ready", raised.exception.detail["code"])

    async def test_workspace_connection_requires_its_model_without_a_budget(self) -> None:
        workspace_id = uuid.uuid4()
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        base_policy = {
            "daily_budget": 0,
            "soft_threshold_percent": 80,
            "hard_threshold_percent": 120,
            "primary_provider": "",
            "primary_model": "",
            "fallback_provider": "",
            "fallback_model": "",
            "primary_connection_id": None,
            "fallback_connection_id": None,
            "max_prompt_tokens": 6000,
            "max_output_tokens": 4096,
        }

        for slot, label in (("primary", "日常"), ("fallback", "备用")):
            with self.subTest(slot=slot):
                db = SimpleNamespace(commit=AsyncMock())
                payload = WorkspaceAiPolicyUpdate(
                    **{
                        f"{slot}_connection_id": uuid.uuid4(),
                        f"{slot}_model": " ",
                    }
                )
                with patch(
                    "app.services.workspace_ai_policy.get_workspace_policy",
                    new=AsyncMock(return_value=SimpleNamespace(**base_policy)),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await update_ai_policy(
                            workspace_id,
                            payload,
                            user=actor,
                            db=db,
                        )

                self.assertEqual(422, raised.exception.status_code)
                self.assertEqual(
                    "workspace_connection_model_required",
                    raised.exception.detail["code"],
                )
                self.assertIn(label, raised.exception.detail["message"])
                db.commit.assert_not_awaited()

    async def test_budget_rejects_unknown_price_using_connection_provider_kind(self) -> None:
        workspace_id = uuid.uuid4()
        primary_connection_id = uuid.uuid4()
        fallback_connection_id = uuid.uuid4()
        actor = SimpleNamespace(id=uuid.uuid4(), role="admin")
        policy = SimpleNamespace(
            daily_budget=0,
            soft_threshold_percent=80,
            hard_threshold_percent=120,
            primary_provider="dev",
            primary_model="",
            fallback_provider="dev",
            fallback_model="",
            primary_connection_id=None,
            fallback_connection_id=None,
            max_prompt_tokens=6000,
            max_output_tokens=4096,
        )
        connections = {
            primary_connection_id: SimpleNamespace(
                kind="openai_compatible",
                capabilities=["llm"],
                status="ready",
            ),
            fallback_connection_id: SimpleNamespace(
                kind="ollama",
                capabilities=["llm"],
                status="ready",
            ),
        }
        db = SimpleNamespace(
            get=AsyncMock(side_effect=lambda _model, key: connections.get(key)),
            commit=AsyncMock(),
        )

        with (
            patch(
                "app.services.workspace_ai_policy.get_workspace_policy",
                new=AsyncMock(return_value=policy),
            ),
            patch(
                "app.services.settings_service.get_effective_settings",
                new=AsyncMock(
                    return_value={
                        "llm_provider": "dev",
                        "llm_pricing_mode": "catalog",
                        "embedding_provider": "dev",
                        "rerank_provider": "none",
                        "vision_provider": "dev",
                        "ocr_provider": "dev",
                    }
                ),
            ),
            patch(
                "app.services.workspace_ai_policy.record_audit_log",
                new_callable=AsyncMock,
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await update_ai_policy(
                    workspace_id,
                    WorkspaceAiPolicyUpdate(
                        daily_budget=10,
                        primary_connection_id=primary_connection_id,
                        primary_model="unknown-paid-model",
                        fallback_connection_id=fallback_connection_id,
                        fallback_model="local-model",
                    ),
                    user=actor,
                    db=db,
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "model_pricing_not_configured",
            raised.exception.detail["code"],
        )
        db.commit.assert_not_awaited()

    async def test_workspace_budget_rejects_unknown_shared_embedding_price(self) -> None:
        workspace_id = uuid.uuid4()
        policy = SimpleNamespace(
            daily_budget=0,
            soft_threshold_percent=80,
            hard_threshold_percent=120,
            primary_provider="dev",
            primary_model="dev-llm",
            fallback_provider="dev",
            fallback_model="dev-llm",
            primary_connection_id=None,
            fallback_connection_id=None,
            max_prompt_tokens=6000,
            max_output_tokens=4096,
        )
        db = SimpleNamespace(commit=AsyncMock())

        with (
            patch(
                "app.services.workspace_ai_policy.get_workspace_policy",
                new=AsyncMock(return_value=policy),
            ),
            patch(
                "app.services.settings_service.get_effective_settings",
                new=AsyncMock(
                    return_value={
                        "llm_provider": "dev",
                        "llm_model": "dev-llm",
                        "llm_pricing_mode": "catalog",
                        "embedding_provider": "openai",
                        "embedding_model": "unknown-embedding-model",
                        "rerank_provider": "none",
                        "vision_provider": "dev",
                        "ocr_provider": "dev",
                    }
                ),
            ),
            patch(
                "app.services.workspace_ai_policy.record_audit_log",
                new_callable=AsyncMock,
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await update_ai_policy(
                    workspace_id,
                    WorkspaceAiPolicyUpdate(daily_budget=10),
                    user=SimpleNamespace(id=uuid.uuid4(), role="admin"),
                    db=db,
                )

        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(
            "embedding_connection_not_configured",
            raised.exception.detail["code"],
        )
        db.commit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
