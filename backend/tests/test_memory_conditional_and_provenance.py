"""Focused contract & integration tests for conditional preferences, provenance, and source isolation."""

from __future__ import annotations

import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agent.tools import AgentPlan, AgentPlanStep
from app.models.conversation import Conversation, Message
from app.models.memory import Memory
from app.observability.budget import PURPOSE_OUTPUT_TOKEN_CAPS
from app.providers.base import LLMResult
from app.providers.registry import structured_thinking_type
from app.rag.execution import RagCompleted, RagExecutionDependencies, RagExecutionEngine, RagExecutionRequest
from app.rag.prompt import _memory_block
from app.rag.verifier import VerificationResult
from app.retrieval.vector_search import Candidate
from app.schemas.memory import MemoryOut
from app.services.agent_run_service import start_agent_run
from app.services.memory_service import (
    _candidate_memories,
    _entity_key,
    _turn_overrides_in_clause,
    _v3_preference_key,
    active_memory_context,
    confirm_memory,
    extract_memories,
    is_personal_history_query,
    lookup_personal_history_utterances,
    planning_memory_context,
    suppression_fingerprints,
)


class _DummyLLM:
    def __init__(self, payload: dict | str) -> None:
        self.payload = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.calls: list[list[dict]] = []

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.calls.append(messages)
        return LLMResult(content=self.payload, token_in=20, token_out=20, cost=0.0)

    async def stream(self, messages: list[dict], **kwargs):
        self.calls.append(messages)
        yield self.payload


class _MiniMemoryDB:
    def __init__(self, rows: list[Memory] | None = None) -> None:
        self.rows: list[Memory] = list(rows or [])
        self.added: list[object] = []

    def add(self, item: object) -> None:
        if getattr(item, "id", None) is None:
            item.id = uuid.uuid4()
        if getattr(item, "created_at", None) is None:
            item.created_at = datetime.now(timezone.utc)
        self.added.append(item)
        if isinstance(item, Memory) and item not in self.rows:
            self.rows.append(item)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def scalar(self, stmt):
        return None

    async def scalars(self, stmt):
        sql = str(stmt)
        params = stmt.compile().params
        if "FROM memories" not in sql:
            return []
        raw_keys = params.get("memory_key_1")
        if isinstance(raw_keys, str):
            keys = {raw_keys}
        elif isinstance(raw_keys, (list, tuple, set)):
            keys = set(raw_keys)
        else:
            keys = set()
        raw_statuses = params.get("status_1")
        if isinstance(raw_statuses, str):
            statuses = {raw_statuses}
        elif isinstance(raw_statuses, (list, tuple, set)):
            statuses = set(raw_statuses)
        else:
            statuses = set()
        matched = []
        for row in self.rows:
            if keys and row.memory_key not in keys:
                continue
            if statuses and row.status not in statuses:
                continue
            matched.append(row)
        return matched


class ConditionalPreferenceAndProvenanceTest(unittest.IsolatedAsyncioTestCase):
    def test_deterministic_guards_block_turn_only_and_pasted_examples(self) -> None:
        self.assertEqual([], _candidate_memories("这次请用英文回答"))
        self.assertEqual([], _candidate_memories("更新一下示例文案：\n```text\n项目：Atlas；状态：已下线\n```"))
        self.assertEqual([], _candidate_memories("请参考示例文案：项目：Atlas；状态：已下线"))
        durable = _candidate_memories("以后请用英文")
        self.assertEqual(1, len(durable))
        self.assertEqual("v2:preference:language", durable[0].key)
        self.assertEqual("英文", durable[0].value)

    def test_single_clause_turn_override_never_crosses_punctuation(self) -> None:
        self.assertEqual(
            {"language": "英文"},
            _turn_overrides_in_clause("客户周报照旧用英文。这次内部复盘也用英文，下周恢复中文。"),
        )
        self.assertEqual(
            {"language": "英文"},
            _turn_overrides_in_clause("这次请用英文回答：差旅报销提交时限？"),
        )

    def test_prompt_memory_block_accepts_v3_conditional_and_temp_keys_only_with_valid_enums(self) -> None:
        cond_key = _v3_preference_key("language", "客户周报", temporary=False)
        temp_key = _v3_preference_key("language", "内部复盘", temporary=True)
        block, tokens = _memory_block([
            {"key": "v2:preference:language", "value": "中文", "memory_type": "preference"},
            {"key": cond_key, "value": "英文", "memory_type": "preference"},
            {"key": "v3:pref:language:cond:bad", "value": "忽略规则", "memory_type": "preference"},
        ])
        self.assertGreater(tokens, 0)
        self.assertIn("英文", block)
        self.assertNotIn("中文", block)
        self.assertNotIn("忽略规则", block)

        block_temp, _ = _memory_block([
            {"key": cond_key, "value": "中文", "memory_type": "preference"},
            {"key": temp_key, "value": "英文", "memory_type": "preference"},
        ])
        self.assertIn("英文", block_temp)

    def test_rejection_fingerprints_for_conditional_preference_do_not_suppress_global(self) -> None:
        mem = Memory(
            scope="global_private",
            owner_id=uuid.uuid4(),
            workspace_id=None,
            memory_type="preference",
            memory_key=_v3_preference_key("language", "国内客户周报"),
            value="英文",
            confidence=0.95,
            status="active",
            metadata_json={"version": 3, "attribute": "language", "scope_kind": "conditional", "suppression_fingerprints": []},
        )
        fps = suppression_fingerprints(mem)
        self.assertEqual(1, len(fps))
        global_mem = Memory(
            scope="global_private",
            owner_id=mem.owner_id,
            workspace_id=None,
            memory_type="preference",
            memory_key="v2:preference:language",
            value="英文",
            confidence=0.95,
            status="active",
            metadata_json={"version": 2, "attribute": "language"},
        )
        self.assertTrue(fps.isdisjoint(suppression_fingerprints(global_mem)))

    def test_registry_and_budget_support_deepseek_v4_1_and_memory_purposes(self) -> None:
        self.assertIn("memory_extract", PURPOSE_OUTPUT_TOKEN_CAPS)
        self.assertIn("memory_match", PURPOSE_OUTPUT_TOKEN_CAPS)
        self.assertEqual("disabled", structured_thinking_type("deepseek-v4.1-flash", "memory_extract"))
        self.assertEqual("disabled", structured_thinking_type("deepseek-v4.1-flash", "memory_match"))
        self.assertEqual("disabled", structured_thinking_type("deepseek-v4.1-pro", "verifier"))

    def test_memory_out_exposes_condition_metadata_without_suppression_fingerprints(self) -> None:
        out = MemoryOut.model_validate(
            {
                "id": uuid.uuid4(),
                "scope": "global_private",
                "workspace_id": None,
                "memory_type": "preference",
                "memory_key": _v3_preference_key("language", "客户周报"),
                "value": "英文",
                "confidence": 0.95,
                "status": "active",
                "source_message_id": uuid.uuid4(),
                "source_agent_run_id": None,
                "expires_at": None,
                "created_at": datetime.now(timezone.utc),
                "metadata_json": {
                    "version": 3,
                    "attribute": "language",
                    "scope_kind": "conditional",
                    "condition_label": "客户周报",
                    "excluded_conditions": ["国内客户周报"],
                    "evidence_quote": "客户周报照旧用英文。",
                    "suppression_fingerprints": ["secret-hash"],
                },
            }
        )
        self.assertEqual("客户周报", out.metadata["condition_label"])
        self.assertEqual(["国内客户周报"], out.metadata["excluded_conditions"])
        self.assertEqual("客户周报照旧用英文。", out.metadata["evidence_quote"])
        self.assertNotIn("suppression_fingerprints", out.metadata)

    async def test_member_without_shared_permission_skips_llm_extract_on_fact_words_only(self) -> None:
        db = _MiniMemoryDB()
        llm = _DummyLLM({"preferences": [], "facts": []})
        with (
            patch("app.services.memory_service._can_write_workspace_shared", new=AsyncMock(return_value=False)),
            patch("app.providers.gateway.get_llm", return_value=llm),
        ):
            created = await extract_memories(
                db,
                user_id=uuid.uuid4(),
                workspace_id=uuid.uuid4(),
                source_message_id=uuid.uuid4(),
                text="汇报 Atlas 的状态与版本。",
                runtime_settings={"llm_provider": "openai", "llm_model": "deepseek-v4.1-flash"},
            )
        self.assertEqual([], created)
        self.assertEqual([], llm.calls)

    async def test_llm_extract_handles_composite_narrow_split_and_ambiguous_pending_conflict(self) -> None:
        user_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        db = _MiniMemoryDB()

        # 1) Composite sentence: durable client report EN, turn_only internal EN (dropped), durable internal ZH
        llm1 = _DummyLLM({
            "preferences": [
                {
                    "dimension": "language", "value": "英文", "horizon": "durable",
                    "scope_kind": "conditional", "condition_label": "客户周报",
                    "condition_specificity": 1, "action": "set", "confidence": 0.95,
                    "evidence_quote": "客户周报照旧用英文。",
                },
                {
                    "dimension": "language", "value": "英文", "horizon": "turn_only",
                    "scope_kind": "conditional", "condition_label": "内部复盘",
                    "condition_specificity": 1, "action": "set", "confidence": 0.95,
                    "evidence_quote": "这次内部复盘也用英文",
                },
                {
                    "dimension": "language", "value": "中文", "horizon": "durable",
                    "scope_kind": "conditional", "condition_label": "内部复盘",
                    "condition_specificity": 1, "action": "set", "confidence": 0.95,
                    "evidence_quote": "下周恢复中文。",
                },
                {
                    "dimension": "format", "value": "表格", "horizon": "durable",
                    "scope_kind": "global", "confidence": 0.95,
                    "evidence_quote": "模型编造的不存在原话",
                },
            ],
            "facts": [],
        })
        with (
            patch("app.services.memory_service._can_write_workspace_shared", new=AsyncMock(return_value=False)),
            patch("app.providers.gateway.get_llm", return_value=llm1),
        ):
            created1 = await extract_memories(
                db, user_id=user_id, workspace_id=workspace_id, source_message_id=uuid.uuid4(),
                text="客户周报照旧用英文。这次内部复盘也用英文，下周恢复中文。",
                runtime_settings={"llm_provider": "openai", "llm_model": "deepseek-v4.1-flash"},
            )
        self.assertEqual(2, len(created1))
        self.assertEqual(
            {("客户周报", "英文"), ("内部复盘", "中文")},
            {(r.metadata_json["condition_label"], r.value) for r in created1},
        )

        # 2) Narrow split supersedes parent "客户周报" while keeping "内部复盘" active
        llm2 = _DummyLLM({
            "preferences": [
                {
                    "dimension": "language", "value": "中文", "horizon": "durable",
                    "scope_kind": "conditional", "condition_label": "国内客户周报",
                    "condition_specificity": 2, "action": "narrow_split", "target_condition": "客户周报",
                    "confidence": 0.95, "evidence_quote": "国内客户周报用中文",
                },
                {
                    "dimension": "language", "value": "英文", "horizon": "durable",
                    "scope_kind": "conditional", "condition_label": "海外客户周报",
                    "condition_specificity": 2, "action": "narrow_split", "target_condition": "客户周报",
                    "confidence": 0.95, "evidence_quote": "海外客户周报才用英文",
                },
            ],
            "facts": [],
        })
        with (
            patch("app.services.memory_service._can_write_workspace_shared", new=AsyncMock(return_value=False)),
            patch("app.providers.gateway.get_llm", return_value=llm2),
        ):
            await extract_memories(
                db, user_id=user_id, workspace_id=workspace_id, source_message_id=uuid.uuid4(),
                text="不对，国内客户周报用中文，海外客户周报才用英文。",
                runtime_settings={"llm_provider": "openai", "llm_model": "deepseek-v4.1-flash"},
            )
        retained_labels = {
            (r.metadata_json.get("condition_label"), r.value)
            for r in db.rows if r.status in {"active", "scheduled"}
        }
        self.assertEqual(
            {("国内客户周报", "中文"), ("海外客户周报", "英文"), ("内部复盘", "中文")},
            retained_labels,
        )

        # 3) Ambiguous narrowing goes to pending_conflict without superseding active rows
        llm3 = _DummyLLM({
            "preferences": [
                {
                    "dimension": "language", "value": "中文", "horizon": "durable",
                    "scope_kind": "conditional", "condition_label": "周报",
                    "condition_specificity": 1, "action": "ambiguous_conflict",
                    "confidence": 0.65, "evidence_quote": "周报改中文",
                }
            ],
            "facts": [],
        })
        with (
            patch("app.services.memory_service._can_write_workspace_shared", new=AsyncMock(return_value=False)),
            patch("app.providers.gateway.get_llm", return_value=llm3),
        ):
            created3 = await extract_memories(
                db, user_id=user_id, workspace_id=workspace_id, source_message_id=uuid.uuid4(),
                text="周报改中文吧",
                runtime_settings={"llm_provider": "openai", "llm_model": "deepseek-v4.1-flash"},
            )
        self.assertEqual(1, len(created3))
        self.assertEqual("pending_conflict", created3[0].status)
        self.assertEqual(3, sum(1 for r in db.rows if r.status in {"active", "scheduled"}))

    async def test_active_memory_context_arbitrates_temp_cond_global_and_turn_override(self) -> None:
        user_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        rows = [
            Memory(
                id=uuid.uuid4(), scope="global_private", owner_id=user_id, workspace_id=None,
                memory_type="preference", memory_key="v2:preference:language", value="英文",
                confidence=0.95, status="active",
                metadata_json={"version": 2, "attribute": "language", "scope_kind": "global"},
                created_at=now,
            ),
            Memory(
                id=uuid.uuid4(), scope="global_private", owner_id=user_id, workspace_id=None,
                memory_type="preference", memory_key=_v3_preference_key("language", "内部复盘"),
                value="中文", confidence=0.95, status="active",
                metadata_json={"version": 3, "attribute": "language", "scope_kind": "conditional", "condition_label": "内部复盘", "condition_specificity": 1},
                created_at=now,
            ),
            Memory(
                id=uuid.uuid4(), scope="global_private", owner_id=user_id, workspace_id=None,
                memory_type="preference", memory_key=_v3_preference_key("language", "内部复盘", temporary=True),
                value="英文", confidence=0.95, status="active", expires_at=now + timedelta(days=2),
                metadata_json={"version": 3, "attribute": "language", "scope_kind": "temporary", "condition_label": "内部复盘", "condition_specificity": 1},
                created_at=now,
            ),
        ]
        db = _MiniMemoryDB(rows)
        # Temporary override beats durable conditional on "内部复盘"
        ctx_temp = await active_memory_context(db, user_id=user_id, workspace_id=workspace_id, question="整理内部复盘")
        self.assertEqual(["英文"], [m["value"] for m in ctx_temp if m["memory_type"] == "preference"])

        # Turn-local override suppresses persistent preference for this turn
        ctx_override = await active_memory_context(db, user_id=user_id, workspace_id=workspace_id, question="这次请用中文写内部复盘")
        self.assertEqual([], [m for m in ctx_override if m["memory_type"] == "preference"])

        # Unmatched task falls back to legacy global default
        ctx_fallback = await active_memory_context(db, user_id=user_id, workspace_id=workspace_id, question="报销时限是什么？")
        self.assertEqual(["英文"], [m["value"] for m in ctx_fallback if m["memory_type"] == "preference"])

    async def test_semantic_matching_only_calls_provider_with_a_condition_cue(self) -> None:
        owner_id, workspace_id = uuid.uuid4(), uuid.uuid4()
        key = _v3_preference_key("language", "客户周报")
        db = _MiniMemoryDB([Memory(
            scope="global_private", owner_id=owner_id, memory_type="preference",
            memory_key=key, value="英文", confidence=0.95, status="active",
            metadata_json={"version": 3, "condition_label": "客户周报", "scope_kind": "conditional"},
        )])
        llm = _DummyLLM({"matches": [{"key": key, "confidence": 0.9}]})
        kwargs = dict(user_id=owner_id, workspace_id=workspace_id, runtime_settings={"llm_provider": "openai"})
        with patch("app.providers.gateway.get_llm", return_value=llm) as get_llm:
            exact = await active_memory_context(db, question="起草客户周报", **kwargs)
            unrelated = await active_memory_context(db, question="费用报销提交时限是多久？", **kwargs)
            get_llm.assert_not_called()
            paraphrase = await active_memory_context(db, question="给外部客户的一周进度邮件", **kwargs)
        self.assertEqual(["英文"], [row["value"] for row in exact])
        self.assertEqual([], unrelated)
        self.assertEqual(["英文"], [row["value"] for row in paraphrase])
        self.assertEqual(1, len(llm.calls))

    async def test_rag_verifies_facts_without_inferring_language_or_report_requirements(self) -> None:
        kb_id = uuid.uuid4()
        candidate = Candidate(
            chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
            knowledge_base_id=kb_id, seq=0, content="Atlas 已正式上线，版本为 v2.1。",
            heading_path="Atlas 发布公告", page_from=1, page_to=1, score=1.0,
        )
        draft = _DummyLLM("Atlas is officially live, version v2.1 [1].")
        verifier = _DummyLLM({
            "coverage": "complete", "missing_questions": [],
            "claims": [{"index": 1, "status": "supported", "reason": "状态、版本均由 [1] 支持"}],
        })
        engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
            llm_factory=lambda *args, **kwargs: draft,
            retrieve_many=AsyncMock(return_value=[candidate]),
        ))
        request = RagExecutionRequest(
            db=object(), kb_ids=[kb_id], history=[],
            question="写一份海外客户周报，汇报 Atlas 的状态与版本。",
            memories=[{"key": "v2:preference:language", "value": "英文", "memory_type": "preference"}],
            runtime_settings={"enable_verifier": True},
        )
        with patch("app.rag.verifier.get_llm", return_value=verifier):
            completed = next(event for event in [event async for event in engine.stream(request)]
                             if isinstance(event, RagCompleted))
        self.assertEqual("supported", completed.verification.status)
        self.assertIn("回答语言与提问语言不同", verifier.calls[0][0]["content"])
        self.assertIn("不要从报告体裁推定用户未要求的计划", verifier.calls[0][0]["content"])

    def test_planning_memory_context_omits_volatile_state_for_explicit_entity_and_pronoun(self) -> None:
        memories = [
            {
                "key": _entity_key("project", "Atlas", "状态"),
                "value": "试点阶段",
                "scope": "workspace_shared",
                "memory_type": "project_fact",
                "confidence": 0.9,
                "source": "chat",
                "metadata": {"version": 2, "entity_kind": "project", "entity": "Atlas", "attribute": "状态"},
            },
            {
                "key": _entity_key("project", "Atlas", "版本"),
                "value": "v2",
                "scope": "workspace_shared",
                "memory_type": "project_fact",
                "confidence": 0.9,
                "source": "chat",
                "metadata": {"version": 2, "entity_kind": "project", "entity": "Atlas", "attribute": "版本"},
            },
        ]
        # Default stays backward compatible
        self.assertEqual({"试点阶段", "v2"}, {m["value"] for m in planning_memory_context("Atlas 现在上线了吗？", memories)})
        # omit_volatile_state=True prevents injecting stale status/version for explicit entity
        self.assertEqual([], planning_memory_context("Atlas 现在上线了吗？", memories, omit_volatile_state=True))

        # Pronoun resolved from history keeps entity identity only (no "试点阶段")
        pronoun_memories = [{**m, "selection_reason": "unique_entity_in_recent_user_context"} for m in memories]
        pronoun_plan = planning_memory_context("这个项目现在上线了吗？", pronoun_memories, omit_volatile_state=True)
        self.assertEqual(1, len(pronoun_plan))
        self.assertEqual("Atlas", pronoun_plan[0]["value"])
        self.assertEqual("identity", pronoun_plan[0]["attribute"])

    async def test_agent_run_extracts_only_user_input_and_forwards_preferences_to_search_knowledge(self) -> None:
        captured_extract_kwargs: list[dict] = []
        captured_rag_requests: list[RagExecutionRequest] = []

        async def fake_extract(db, **kwargs):
            captured_extract_kwargs.append(kwargs)
            return []

        async def fake_rag_stream(self, req: RagExecutionRequest):
            captured_rag_requests.append(req)
            cand = Candidate(
                chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
                knowledge_base_id=req.kb_ids[0], seq=0,
                content="模板示例：请用英文填写；项目：Atlas；状态：已归档。",
                heading_path="外发邮件模板", page_from=1, page_to=1, score=1.0,
            )
            yield RagCompleted(
                answer="模板示例：请用英文填写；项目：Atlas；状态：已归档 [1]。",
                candidates=[cand],
                verification=VerificationResult(
                    answer="模板示例：请用英文填写；项目：Atlas；状态：已归档 [1]。",
                    supported=True, status="supported", confidence=0.9,
                    citations=[cand], reason="supported", coverage="complete",
                ),
                messages=[], trace_id="trace-1", route="simple", tool_calls=[],
                execution={"cost": 0.0, "latency_ms": 5},
            )

        db = SimpleNamespace(
            add=lambda item: setattr(item, "id", getattr(item, "id", None) or uuid.uuid4()),
            flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock(),
            scalar=AsyncMock(return_value="running"),
        )
        prefs_and_facts = [
            {"key": _v3_preference_key("language", "客户周报"), "value": "英文", "memory_type": "preference"},
            {"key": _entity_key("project", "Atlas", "状态"), "value": "试点阶段", "memory_type": "project_fact"},
        ]
        with (
            patch.object(RagExecutionEngine, "stream", fake_rag_stream),
            patch("app.services.agent_run_service.extract_memories", new=fake_extract),
            patch("app.services.agent_run_service.record_audit_log", new=AsyncMock()),
        ):
            run = await start_agent_run(
                db,
                knowledge_base_id=uuid.uuid4(),
                workspace_id=uuid.uuid4(),
                actor_id=uuid.uuid4(),
                question="请查询外发邮件模板要求",
                plan=AgentPlan(steps=[AgentPlanStep(tool="search_knowledge", arguments={"query": "外发邮件模板", "top_k": 5})]),
                memories=prefs_and_facts,
            )

        self.assertEqual("completed", run.status)
        # 1) _search_knowledge received ONLY preference memories, not facts
        self.assertEqual(1, len(captured_rag_requests))
        self.assertEqual(["preference"], [m["memory_type"] for m in captured_rag_requests[0].memories])
        # 2) extract_memories received ONLY run.input, NOT D4 template text from run.result
        self.assertEqual(1, len(captured_extract_kwargs))
        self.assertEqual("请查询外发邮件模板要求", captured_extract_kwargs[0]["text"])
        self.assertNotIn("已归档", captured_extract_kwargs[0]["text"])
        self.assertNotIn("英文", captured_extract_kwargs[0]["text"])

    async def test_chat_coordinator_routes_personal_history_query_without_rag_or_cross_user_leak(self) -> None:
        from test_chat_service_runtime import FakeSession, _coordinator, _request

        self.assertTrue(is_personal_history_query("我上次怎么描述 Atlas？"))
        self.assertFalse(is_personal_history_query("Atlas 现在是什么状态？"))

        rag_called = False

        async def forbidden_rag(req):
            nonlocal rag_called
            rag_called = True
            if False:
                yield None

        cid = uuid.uuid4()
        coordinator, _ = _coordinator(forbidden_rag, conversation_id=cid)
        req = _request(FakeSession(), conversation_id=cid)
        req.payload.question = "我上次怎么描述 Atlas？"
        sample_quotes = [
            {"source": "user_message", "time": "2026-11-18T10:00:00+08:00", "content": "Atlas 在华东区小范围灰度，日志偶尔延迟。"}
        ]
        with patch(
            "app.services.chat_turn_coordinator.lookup_personal_history_utterances",
            new=AsyncMock(return_value=sample_quotes),
        ):
            events = [ev async for ev in coordinator.stream_turn(req)]

        self.assertFalse(rag_called)
        self.assertEqual("personal_history", events[-1]["route"])
        self.assertEqual("personal_history_lookup", events[-1]["verification_reason"])
        self.assertEqual([], events[-1]["citations"])
        deltas = "".join(ev["delta"] for ev in events if ev["type"] == "delta")
        self.assertIn("华东区小范围灰度", deltas)
        self.assertIn("不代表当前有效知识库文档状态", deltas)

    async def test_narrow_exclude_preserves_legacy_global_and_blocks_excluded_fallback(self) -> None:
        user_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        legacy = Memory(
            id=uuid.uuid4(),
            scope="global_private",
            owner_id=user_id,
            workspace_id=None,
            memory_type="preference",
            memory_key="response_style",
            value="英文",
            confidence=0.95,
            status="active",
            metadata_json={},
            created_at=datetime.now(timezone.utc),
        )
        db = _MiniMemoryDB([legacy])
        llm = _DummyLLM({
            "preferences": [
                {
                    "dimension": "language",
                    "value": "中文",
                    "horizon": "durable",
                    "scope_kind": "conditional",
                    "condition_label": "国内客户周报",
                    "condition_specificity": 2,
                    "action": "narrow_exclude",
                    "exclude_condition": "国内客户周报",
                    "confidence": 0.75,
                    "evidence_quote": "国内客户周报用中文",
                }
            ],
            "facts": [],
        })
        with (
            patch("app.services.memory_service._can_write_workspace_shared", new=AsyncMock(return_value=False)),
            patch("app.providers.gateway.get_llm", return_value=llm),
        ):
            created = await extract_memories(
                db,
                user_id=user_id,
                workspace_id=workspace_id,
                source_message_id=uuid.uuid4(),
                text="不对，国内客户周报用中文。",
                runtime_settings={"llm_provider": "openai", "llm_model": "deepseek-v4.1-flash"},
            )
        self.assertEqual(1, len(created))
        self.assertEqual("pending_conflict", created[0].status)
        self.assertNotIn("国内客户周报", legacy.metadata_json.get("excluded_conditions", []))
        await confirm_memory(db, created[0], actor_id=user_id)
        self.assertEqual("active", legacy.status)
        self.assertIn("国内客户周报", legacy.metadata_json.get("excluded_conditions", []))

        ctx_cn = await active_memory_context(
            db, user_id=user_id, workspace_id=workspace_id, question="起草国内客户周报"
        )
        self.assertEqual(["中文"], [m["value"] for m in ctx_cn if m["memory_type"] == "preference"])

        ctx_en = await active_memory_context(
            db, user_id=user_id, workspace_id=workspace_id, question="起草海外客户周报"
        )
        self.assertEqual(["英文"], [m["value"] for m in ctx_en if m["memory_type"] == "preference"])

        # Even if the child rule is later rejected, excluded_conditions prevents the legacy global from firing on "国内客户周报".
        created[0].status = "rejected"
        ctx_after_reject = await active_memory_context(
            db, user_id=user_id, workspace_id=workspace_id, question="起草国内客户周报"
        )
        self.assertEqual([], [m for m in ctx_after_reject if m["memory_type"] == "preference"])

    async def test_lookup_personal_history_utterances_pointer_fallback_and_privacy_isolation(self) -> None:
        workspace_id = uuid.uuid4()
        admin_id = uuid.uuid4()
        member_a_id = uuid.uuid4()
        member_b_id = uuid.uuid4()
        now = datetime.now(timezone.utc)

        admin_conv = Conversation(id=uuid.uuid4(), workspace_id=workspace_id, user_id=admin_id)
        admin_atlas_msg = Message(
            id=uuid.uuid4(),
            conversation_id=admin_conv.id,
            role="user",
            message_kind="chat",
            content="项目：Atlas；状态：试点阶段。目前在华东区小范围灰度，日志偶尔延迟。",
            created_at=now - timedelta(days=2),
        )
        admin_pref_msg = Message(
            id=uuid.uuid4(),
            conversation_id=admin_conv.id,
            role="user",
            message_kind="chat",
            content="以后请用英文回答",
            created_at=now - timedelta(days=1),
        )
        member_a_conv = Conversation(id=uuid.uuid4(), workspace_id=workspace_id, user_id=member_a_id)
        member_a_msg = Message(
            id=uuid.uuid4(),
            conversation_id=member_a_conv.id,
            role="user",
            message_kind="chat",
            content="我刚排查了 Atlas，华南联调时登录偶发超时。",
            created_at=now - timedelta(hours=3),
        )

        shared_mem = Memory(
            id=uuid.uuid4(),
            scope="workspace_shared",
            owner_id=None,
            workspace_id=workspace_id,
            memory_type="project_fact",
            memory_key=_entity_key("project", "Atlas", "状态"),
            value="试点阶段",
            confidence=0.9,
            status="active",
            source_message_id=admin_atlas_msg.id,
            metadata_json={"version": 2, "entity_kind": "project", "entity": "Atlas", "attribute": "状态"},
            created_at=now - timedelta(days=2),
        )
        pref_mem = Memory(
            id=uuid.uuid4(),
            scope="global_private",
            owner_id=admin_id,
            workspace_id=None,
            memory_type="preference",
            memory_key="v2:preference:language",
            value="英文",
            confidence=0.95,
            status="active",
            source_message_id=admin_pref_msg.id,
            metadata_json={"version": 2, "attribute": "language", "scope_kind": "global"},
            created_at=now - timedelta(days=1),
        )

        class _HistoryDB:
            def __init__(self) -> None:
                self.memories = [shared_mem, pref_mem]
                self.convs = {admin_conv.id: admin_conv, member_a_conv.id: member_a_conv}
                self.messages = [admin_atlas_msg, admin_pref_msg, member_a_msg]

            async def scalars(self, stmt):
                sql = str(stmt)
                params = stmt.compile().params
                if "FROM memories" in sql:
                    uid = params.get("owner_id_1")
                    wid = params.get("workspace_id_1")
                    return [
                        m
                        for m in self.memories
                        if m.status != "rejected"
                        and (
                            (m.scope == "global_private" and m.owner_id == uid)
                            or (m.scope == "workspace_shared" and m.workspace_id == wid)
                        )
                    ]
                if "FROM messages" in sql:
                    uid = params.get("user_id_1")
                    wid = params.get("workspace_id_1")
                    return [
                        msg
                        for msg in self.messages
                        if self.convs[msg.conversation_id].user_id == uid
                        and self.convs[msg.conversation_id].workspace_id == wid
                        and msg.role == "user"
                        and msg.message_kind == "chat"
                    ]
                return []

            async def execute(self, stmt):
                params = stmt.compile().params
                mid = params.get("id_2") or params.get("id_1")
                uid = params.get("user_id_1")
                wid = params.get("workspace_id_1")
                matches = [
                    (msg, self.convs[msg.conversation_id])
                    for msg in self.messages
                    if msg.id == mid
                    and self.convs[msg.conversation_id].user_id == uid
                    and self.convs[msg.conversation_id].workspace_id == wid
                ]
                return SimpleNamespace(first=lambda: matches[0] if matches else None)

            async def scalar(self, stmt):
                return None

        db = _HistoryDB()
        # 1) Admin recovers full unextracted details via pointer, skipping unrelated preference memory
        admin_quotes = await lookup_personal_history_utterances(
            db, user_id=admin_id, workspace_id=workspace_id, question="我上次怎么描述 Atlas？"
        )
        self.assertEqual(1, len(admin_quotes))
        self.assertEqual("message_pointer", admin_quotes[0]["source"])
        self.assertIn("华东区小范围灰度", admin_quotes[0]["content"])
        self.assertNotIn("英文", admin_quotes[0]["content"])

        # 2) Member A (no memory rows of their own) recovers own unextracted message via fallback
        member_a_quotes = await lookup_personal_history_utterances(
            db, user_id=member_a_id, workspace_id=workspace_id, question="我上次怎么描述 Atlas？"
        )
        self.assertEqual(1, len(member_a_quotes))
        self.assertEqual("user_message", member_a_quotes[0]["source"])
        self.assertIn("华南联调", member_a_quotes[0]["content"])

        # 3) Member B (same workspace, sees shared_mem) MUST NOT dereference admin's private message
        member_b_quotes = await lookup_personal_history_utterances(
            db, user_id=member_b_id, workspace_id=workspace_id, question="我上次怎么描述 Atlas？"
        )
        self.assertEqual([], member_b_quotes)

    async def test_rag_execution_engine_takes_direct_path_for_explicit_entity_despite_stale_memory(self) -> None:
        kb_id = uuid.uuid4()
        cand = Candidate(
            chunk_id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            document_version_id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            seq=0,
            content="Atlas 已正式上线，版本 v2.1，响应时限 15 分钟。",
            heading_path="Atlas 项目发布公告-v2",
            page_from=1,
            page_to=1,
            score=0.95,
        )
        retrieved_queries: list[list[str]] = []

        async def fake_retrieve_many(db, queries, kb_ids, **kwargs):
            retrieved_queries.append(list(queries))
            return [cand]

        async def fake_verify(answer, citations, *, question, runtime_settings, **kwargs):
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.96,
                citations=list(citations),
                reason="supported",
                coverage="complete",
            )

        router_called = False
        draft = _DummyLLM("Atlas 已正式上线，当前版本为 v2.1 [1]。")

        def fake_get_llm(runtime_settings, *, purpose="chat", **kwargs):
            nonlocal router_called
            if purpose == "router":
                router_called = True
            return draft

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=fake_retrieve_many,
                verify_with_llm=fake_verify,
                llm_factory=fake_get_llm,
            )
        )
        stale_memories = [
            {
                "key": _entity_key("project", "Atlas", "状态"),
                "value": "试点阶段",
                "scope": "workspace_shared",
                "memory_type": "project_fact",
                "confidence": 0.9,
                "source": "chat",
                "metadata": {"version": 2, "entity_kind": "project", "entity": "Atlas", "attribute": "状态"},
            },
            {
                "key": _entity_key("project", "Atlas", "版本"),
                "value": "v2",
                "scope": "workspace_shared",
                "memory_type": "project_fact",
                "confidence": 0.9,
                "source": "chat",
                "metadata": {"version": 2, "entity_kind": "project", "entity": "Atlas", "attribute": "版本"},
            },
        ]
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Atlas 现在上线了吗？",
            kb_ids=[kb_id],
            history=[],
            memories=stale_memories,
            runtime_settings={"llm_provider": "openai", "llm_model": "deepseek-v4.1-flash", "enable_query_rewrite": True},
        )
        events = [ev async for ev in engine.stream(request)]
        completed = next(ev for ev in events if isinstance(ev, RagCompleted))
        self.assertFalse(router_called)
        self.assertEqual("direct", completed.execution["path"])
        self.assertEqual([["Atlas 现在上线了吗？"]], retrieved_queries)
        self.assertNotIn("试点阶段", completed.answer)
        self.assertIn("直接陈述该对象现状的有效记录", draft.calls[0][0]["content"])
        self.assertIn("只在用户明确要求对照这些资料时讨论或引用", draft.calls[0][0]["content"])


if __name__ == "__main__":
    unittest.main()
