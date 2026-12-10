import unittest
import uuid

from app.providers.dev import DevLLM
from app.rag.prompt import build_chat_messages
from app.rag.verifier import verify_answer_with_llm
from app.retrieval.vector_search import Candidate
from app.services.demo_service import load_demo_documents


def _candidate(content: str) -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="差旅报销制度",
        page_from=1,
        page_to=1,
        score=0.9,
    )


def _demo_vpn_candidates() -> list[Candidate]:
    documents = dict(load_demo_documents())
    paragraphs: list[str] = []
    for filename in ("vpn-quick-guide.md", "incident-and-requests.md"):
        for paragraph in documents[filename].decode("utf-8").split("\n\n"):
            normalized = paragraph.strip()
            if normalized and not normalized.startswith("#"):
                paragraphs.append(normalized)
    return [_candidate(paragraph) for paragraph in paragraphs]


class DevProviderTest(unittest.IsolatedAsyncioTestCase):
    async def test_working_day_question_does_not_deny_its_own_answer(self) -> None:
        candidate = _candidate("员工须在返程后 5 个工作日内提交报销。")
        for question in ("员工须在返程后多久提交报销？", "员工须在返程后几日内提交报销？"):
            answer = (await DevLLM().generate(build_chat_messages(question, [candidate]))).content
            result = await verify_answer_with_llm(
                answer, [candidate], question=question,
                runtime_settings={"llm_provider": "dev", "llm_model": "dev-llm"},
            )
            self.assertTrue(result.supported)
            self.assertEqual("dev_rules", result.verification_mode)
            self.assertEqual([], result.missing_questions)
            self.assertIn("5 个工作日", result.answer)

    async def test_dev_llm_answers_all_demo_vpn_question_types_from_curated_corpus(
        self,
    ) -> None:
        candidates = _demo_vpn_candidates()
        cases = (
            (
                "VPN 是什么，能做什么？",
                ("加密隧道", "内部服务"),
                ("系统时间同步",),
            ),
            (
                "首次使用 VPN 需要满足哪些条件？",
                ("多因素认证", "设备合规"),
                (),
            ),
            (
                "VPN 连接失败时如何排查？",
                ("本地网络", "多因素认证"),
                (),
            ),
            (
                "高优先级 VPN 故障多久响应？",
                ("P1", "15 分钟"),
                ("30 分钟",),
            ),
        )

        for question, expected, forbidden in cases:
            with self.subTest(question=question):
                answer = (
                    await DevLLM().generate(build_chat_messages(question, candidates))
                ).content
                for value in expected:
                    self.assertIn(value, answer)
                for value in forbidden:
                    self.assertNotIn(value, answer)
                self.assertIn("[", answer)

    async def test_dev_llm_answers_vpn_definition_instead_of_setup_details(self) -> None:
        answer = (
            await DevLLM().generate(
                build_chat_messages(
                    "我用 VPN 能干什么？",
                    [
                        _candidate(
                            "VPN（虚拟专用网络）通过加密隧道保护公共网络上的工作流量。"
                            "员工使用 VPN 可以在获准时安全访问需要 VPN 的企业服务。"
                        ),
                        _candidate("设备需要安装受管控的 VPN 客户端，并保持系统时间同步。"),
                    ],
                )
            )
        ).content

        self.assertIn("加密隧道", answer)
        self.assertIn("安全访问", answer)
        self.assertNotIn("系统时间同步", answer)

    async def test_dev_llm_handles_first_person_vpn_purpose_rephrase(self) -> None:
        answer = (
            await DevLLM().generate(
                build_chat_messages(
                    "VPN 是什么，我能用它做什么？",
                    [
                        _candidate(
                            "VPN（虚拟专用网络）通过加密隧道保护公共网络上的工作流量。"
                            "员工使用 VPN 可以在获准时安全访问需要 VPN 的企业服务。"
                        ),
                        _candidate("设备需要安装受管控的 VPN 客户端，并保持系统时间同步。"),
                    ],
                )
            )
        ).content

        self.assertIn("加密隧道", answer)
        self.assertIn("安全访问", answer)
        self.assertNotIn("系统时间同步", answer)

    async def test_dev_llm_refuses_when_only_the_topic_overlaps(self) -> None:
        answer = (
            await DevLLM().generate(
                build_chat_messages(
                    "VPN 可以报销吗？",
                    [_candidate("VPN 通过加密隧道保护公共网络上的工作流量。")],
                )
            )
        ).content

        self.assertEqual("未在知识库中找到充分依据，无法基于知识库回答。", answer)

    async def test_dev_verifier_rejects_grounded_but_irrelevant_answer(self) -> None:
        candidate = _candidate("设备需要安装受管控的 VPN 客户端，并保持系统时间同步。")
        result = await verify_answer_with_llm(
            "设备需要安装受管控的 VPN 客户端，并保持系统时间同步 [1]。",
            [candidate],
            question="VPN 是做什么的？",
            runtime_settings={"llm_provider": "dev", "llm_model": "dev-llm"},
        )

        self.assertFalse(result.supported)
        self.assertEqual("coverage_incomplete", result.reason)
        self.assertEqual("partial", result.coverage)

    async def test_dev_llm_generates_grounded_answer_that_passes_verifier(self) -> None:
        candidate = _candidate("差旅报销制度要求员工在行程结束后7天内提交报销申请。")
        answer = (
            await DevLLM().generate(
                build_chat_messages("差旅报销需要在多久内提交申请?", [candidate])
            )
        ).content

        self.assertIn("7天", answer)
        self.assertIn("[1]", answer)

        result = await verify_answer_with_llm(
            answer,
            [candidate],
            runtime_settings={"llm_provider": "dev", "llm_model": "dev-llm"},
        )
        self.assertTrue(result.supported)
        self.assertEqual(result.status, "supported")
        self.assertEqual(result.verification_mode, "dev_rules")
        self.assertEqual(result.claims_total, 1)

    async def test_dev_llm_selects_relevant_later_evidence_and_citation(self) -> None:
        answer = (
            await DevLLM().generate(
                build_chat_messages(
                    "员工离职时账号冻结和令牌吊销如何处理?",
                    [
                        _candidate("服务台工作日提供人工支持。"),
                        _candidate("员工离职时触发账号冻结、令牌吊销和设备回收。"),
                    ],
                )
            )
        ).content

        self.assertIn("账号冻结", answer)
        self.assertIn("[2]", answer)


if __name__ == "__main__":
    unittest.main()
