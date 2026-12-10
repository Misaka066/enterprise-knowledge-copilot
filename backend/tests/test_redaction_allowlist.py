"""Q-01: corporate contact details on an allowlist stay verbatim; personal data does not."""

import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.knowledge_bases import update_kb
from app.ingestion.base import Block, ParsedDocument
from app.ingestion.pipeline import (
    _candidate_fingerprint,
    _diagnostic_metadata,
    _finalise_version_metadata,
    _recorded_quality_policy,
    _recorded_redaction,
)
from app.ingestion.redaction import (
    POLICY_VERSION,
    AllowlistError,
    RedactionAllowlist,
    normalize_allowlist,
    redact_text_value,
)
from app.models.document import DocumentVersion
from app.models.knowledge_base import KnowledgeBase
from app.schemas.knowledge_base import KnowledgeBaseUpdate
from app.services.redaction_policy import redaction_allowlist_for
from app.services.settings_service import _normalize, default_settings

CORP = RedactionAllowlist.from_mappings(
    {
        "email_domains": ["@corp.example.com"],
        "ip_cidrs": ["10.0.0.0/8"],
        "phone_numbers": ["+86 138-0013-8000"],
        "service_accounts": ["print_admin01"],
    }
)

# Main report appendix A.1 samples.
SAMPLES = [
    "VPN 故障请发邮件至 itsupport@corp.example.com，或拨打值班手机 13800138000。",
    "VPN 网关地址：10.20.30.40，DNS 设为 10.0.0.2。",
    "打印机账号：print_admin01，联系人：王建国，地址：上海市浦东新区张江路88号3号楼",
    "采购单号 4111111111111111 已审批",
]


class RedactionAllowlistTest(unittest.TestCase):
    def test_appendix_samples_keep_allowlisted_corporate_contacts(self) -> None:
        kept = [redact_text_value(sample, CORP)[0] for sample in SAMPLES]
        self.assertEqual(SAMPLES[0], kept[0])
        self.assertEqual(SAMPLES[1], kept[1])
        # Names and addresses are personal data even next to a service account.
        self.assertEqual("打印机账号：print_admin01，联系人：[NAME_1]，地址：[ADDRESS_1]", kept[2])
        self.assertEqual(SAMPLES[3], kept[3])

    def test_values_outside_the_allowlist_are_still_redacted(self) -> None:
        text, report = redact_text_value(
            "私人邮箱 wang@gmail.com，子公司 ops@hk.corp.example.com，外网 8.8.8.8，"
            "手机 13900139000，账号：someone_else",
            CORP,
        )
        self.assertEqual(
            "私人邮箱 [EMAIL_1]，子公司 ops@hk.corp.example.com，外网 [IP_ADDRESS_1]，"
            "手机 [PHONE_1]，账号：[ACCOUNT_1]",
            text,
        )
        metadata = report.as_metadata()
        self.assertEqual(POLICY_VERSION, metadata["policy_version"])
        self.assertEqual({"EMAIL": 1}, metadata["allowlisted"])
        self.assertEqual(CORP.digest(), metadata["allowlist_sha256"])
        self.assertEqual(4, report.redacted_values)

    def test_lookalike_domain_is_not_allowlisted(self) -> None:
        self.assertEqual(
            "[EMAIL_1]", redact_text_value("a@evilcorp.example.com", CORP)[0]
        )

    def test_without_allowlist_everything_is_redacted_as_before(self) -> None:
        text, report = redact_text_value(SAMPLES[0])
        self.assertEqual("VPN 故障请发邮件至 [EMAIL_1]，或拨打值班手机 [PHONE_1]。", text)
        self.assertNotIn("allowlisted", report.as_metadata())

    def test_card_numbers_need_card_wording_nearby(self) -> None:
        # Luhn-valid order numbers are left alone; the trailing space survives.
        self.assertEqual("采购单号 4111111111111111 已审批", redact_text_value(SAMPLES[3])[0])
        for text in (
            "信用卡卡号 4111 1111 1111 1111 已冻结",
            "请向 card 4111-1111-1111-1111 退款",
            "银行账户 6222021234567890128",
        ):
            with self.subTest(text=text):
                redacted = redact_text_value(text)[0]
                self.assertIn("[BANK_CARD_1]", redacted)
                self.assertNotIn("1111 1111", redacted)
        self.assertEqual(
            "卡号 [BANK_CARD_1] 已冻结", redact_text_value("卡号 4111111111111111 已冻结")[0]
        )

    def test_normalize_is_canonical_and_rejects_bad_entries(self) -> None:
        self.assertEqual(
            {
                "email_domains": ["corp.example.com"],
                "ip_cidrs": ["10.0.0.0/8", "192.168.1.0/24"],
                "phone_numbers": ["13800138000", "4008001234"],
                "service_accounts": ["print_admin01"],
            },
            normalize_allowlist(
                {
                    "email_domains": ["@Corp.Example.com", "corp.example.com"],
                    "ip_cidrs": ["192.168.1.7/24", "10.1.2.3/8"],
                    "phone_numbers": ["+86 13800138000", "400-800-1234"],
                    "service_accounts": [" print_admin01 "],
                }
            ),
        )
        for bad in (
            {"email_domains": ["not a domain"]},
            {"ip_cidrs": ["10.0.0.0/33"]},
            {"ip_cidrs": ["fe80::/10"]},
            {"phone_numbers": ["12"]},
            {"service_accounts": ["王建国"]},
            {"names": ["王建国"]},
            {"email_domains": "corp.example.com"},
            {"email_domains": [f"d{index}.example.com" for index in range(101)]},
        ):
            with self.subTest(bad=bad), self.assertRaises(AllowlistError):
                normalize_allowlist(bad)
        # Stored values written under an older rule never break ingestion.
        self.assertEqual(
            ["corp.example.com"],
            normalize_allowlist({"email_domains": ["corp.example.com", "bad value"]}, strict=False)[
                "email_domains"
            ],
        )

    def test_merge_and_digest(self) -> None:
        merged = RedactionAllowlist.from_mappings(
            {"email_domains": ["corp.example.com"]}, {"ip_cidrs": ["10.0.0.0/8"]}
        )
        self.assertTrue(merged.allows("EMAIL", "a@corp.example.com"))
        self.assertTrue(merged.allows("IP_ADDRESS", "10.9.9.9"))
        self.assertEqual(
            merged.digest(),
            RedactionAllowlist.from_mappings(
                {"ip_cidrs": ["10.1.1.1/8"], "email_domains": ["@CORP.example.com"]}
            ).digest(),
        )
        self.assertEqual("", RedactionAllowlist.from_mappings(None, {}).digest())
        self.assertFalse(RedactionAllowlist.from_mappings(None))


class AllowlistInIngestionTest(unittest.TestCase):
    def test_finalise_applies_the_allowlist_and_binds_it_to_the_candidate(self) -> None:
        def run(allowlist):
            version = DocumentVersion(id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=1, file_hash="f")
            parsed = ParsedDocument(
                blocks=[Block(text="服务台邮箱 itsupport@corp.example.com，私人邮箱 wang@gmail.com。")],
                parser_name="native_text",
            )
            kwargs = {} if allowlist is None else {"allowlist": allowlist}
            _finalise_version_metadata(
                parsed=parsed, version=version, preflight=None, parser_profile="auto",
                route_reasons=[], fallback_engine=None, parse_started=0.0, **kwargs,
            )
            return parsed, version

        plain, plain_version = run(None)
        kept, kept_version = run(CORP)
        self.assertEqual("服务台邮箱 [EMAIL_1]，私人邮箱 [EMAIL_2]。", plain.blocks[0].text)
        self.assertEqual("服务台邮箱 itsupport@corp.example.com，私人邮箱 [EMAIL_1]。", kept.blocks[0].text)
        self.assertEqual({"EMAIL": 1}, kept.metadata["redaction"]["allowlisted"])
        # The source text hash is the same; the approval identity is not.
        self.assertEqual(plain_version.normalized_text_hash, kept_version.normalized_text_hash)
        self.assertNotEqual(plain_version.candidate_fingerprint, kept_version.candidate_fingerprint)

    def test_approval_identity_is_rebuilt_from_what_the_candidate_recorded(self) -> None:
        version = DocumentVersion(id=uuid.uuid4(), document_id=uuid.uuid4(), version_no=2, file_hash="f")
        parsed = ParsedDocument(blocks=[Block(text="邮箱 itsupport@corp.example.com")], parser_name="native_text")
        _finalise_version_metadata(
            parsed=parsed, version=version, preflight=None, parser_profile="auto",
            route_reasons=[], fallback_engine=None, parse_started=0.0, allowlist=CORP,
        )

        def rebuilt(candidate):
            policy, digest = _recorded_redaction(candidate)
            return _candidate_fingerprint(
                candidate, parser_profile=candidate.parser_profile, parser_name=candidate.parser_name,
                normalized_text_hash=candidate.normalized_text_hash,
                quality_policy=_recorded_quality_policy(candidate),
                redaction_policy=policy, redaction_allowlist=digest,
            )

        version.parser_profile = "auto"
        self.assertEqual(version.candidate_fingerprint, rebuilt(version))
        # A candidate parsed under the previous policy keeps its identity after the upgrade.
        older = DocumentVersion(
            file_hash="f", parser_profile="auto", parser_name="native_text", normalized_text_hash="h",
            parse_metadata={"redaction": {"policy_version": "pii-local-v1"}, "quality_report": {"policy_version": "q"}},
        )
        older.candidate_fingerprint = _candidate_fingerprint(
            older, parser_profile="auto", parser_name="native_text", normalized_text_hash="h",
            quality_policy="q", redaction_policy="pii-local-v1",
        )
        self.assertEqual(older.candidate_fingerprint, rebuilt(older))

    def test_stored_digests_are_not_mistaken_for_phone_numbers(self) -> None:
        digest = "ab13800138000" + "c" * 51
        stored = _diagnostic_metadata({"redaction": {"allowlist_sha256": digest, "note": "手机 13800138000"}})
        self.assertEqual(digest, stored["redaction"]["allowlist_sha256"])
        self.assertEqual("手机 [PHONE_1]", stored["redaction"]["note"])

    def test_candidate_fingerprint_without_allowlist_is_unchanged(self) -> None:
        version = DocumentVersion(file_hash="f")
        base = dict(parser_profile="auto", parser_name="native_text", normalized_text_hash="h", quality_policy="q")
        self.assertEqual(
            _candidate_fingerprint(version, **base),
            _candidate_fingerprint(version, **base, redaction_allowlist=""),
        )


class AllowlistSourcesTest(unittest.IsolatedAsyncioTestCase):
    async def test_test_doubles_fall_back_to_runtime_settings_or_nothing(self) -> None:
        self.assertFalse(await redaction_allowlist_for(object(), uuid.uuid4()))
        allowlist = await redaction_allowlist_for(
            object(), None, runtime_settings={"redaction_allowlist": {"email_domains": ["corp.example.com"]}}
        )
        self.assertTrue(allowlist.allows("EMAIL", "a@corp.example.com"))

    def test_platform_default_is_normalized_and_persisted(self) -> None:
        self.assertEqual(
            {"email_domains": [], "ip_cidrs": [], "phone_numbers": [], "service_accounts": []},
            default_settings()["redaction_allowlist"],
        )
        normalized = _normalize({"redaction_allowlist": {"email_domains": ["@Corp.example.com", "x y"]}})
        self.assertEqual(["corp.example.com"], normalized["redaction_allowlist"]["email_domains"])


class KnowledgeBaseAllowlistApiTest(unittest.IsolatedAsyncioTestCase):
    async def _patch(self, kb, payload, *, permission=None):
        db = AsyncMock()
        db.get = AsyncMock(return_value=kb)
        audit = AsyncMock()
        with (
            patch("app.api.v1.knowledge_bases.require_kb_permission", new=permission or AsyncMock()) as require,
            patch("app.api.v1.knowledge_bases.record_audit_log", new=audit),
            patch("app.api.v1.knowledge_bases._get_knowledge_base_out", new=AsyncMock(return_value=SimpleNamespace())),
        ):
            await update_kb(kb.id, payload, user=SimpleNamespace(id=uuid.uuid4(), role="user"), db=db)
        return require, audit

    async def test_owner_sets_a_canonical_allowlist_and_the_change_is_audited_without_values(self) -> None:
        kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="IT 知识库")
        require, audit = await self._patch(
            kb,
            KnowledgeBaseUpdate(
                redaction_allowlist={"email_domains": ["@Corp.example.com"], "ip_cidrs": ["10.0.0.1/8"]}
            ),
        )
        self.assertEqual(("owner",), require.await_args_list[-1].kwargs["levels"])
        self.assertEqual(["corp.example.com"], kb.redaction_allowlist["email_domains"])
        self.assertEqual(["10.0.0.0/8"], kb.redaction_allowlist["ip_cidrs"])
        call = audit.await_args.kwargs
        self.assertEqual("knowledge_base.redaction_allowlist", call["action"])
        self.assertEqual(1, call["metadata"]["counts"]["email_domains"])
        self.assertNotIn("corp.example.com", str(call["metadata"]))

    async def test_invalid_entry_is_422_and_names_the_list_not_the_value(self) -> None:
        kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="IT 知识库")
        with self.assertRaises(HTTPException) as raised:
            await self._patch(kb, KnowledgeBaseUpdate(redaction_allowlist={"ip_cidrs": ["13800138000"]}))
        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual("invalid_redaction_allowlist", raised.exception.detail["code"])
        self.assertEqual("ip_cidrs", raised.exception.detail["field"])
        self.assertNotIn("13800138000", str(raised.exception.detail))

    async def test_editor_cannot_change_the_allowlist(self) -> None:
        kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=uuid.uuid4(), name="IT 知识库")

        async def only_editors(kb_id, user, db, *, levels):
            if levels == ("owner",):
                raise HTTPException(status_code=403, detail="owner required")

        with self.assertRaises(HTTPException) as raised:
            await self._patch(
                kb,
                KnowledgeBaseUpdate(redaction_allowlist={"email_domains": ["corp.example.com"]}),
                permission=AsyncMock(side_effect=only_editors),
            )
        self.assertEqual(403, raised.exception.status_code)

    def test_schema_rejects_unknown_lists(self) -> None:
        with self.assertRaises(ValidationError):
            KnowledgeBaseUpdate(redaction_allowlist={"names": ["王建国"]})


if __name__ == "__main__":
    unittest.main()
