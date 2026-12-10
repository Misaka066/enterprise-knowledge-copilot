"""Suite identity, knowledge-base settings and agent cases for it_ops_multiformat_v1."""

from __future__ import annotations

META = {
    "schema_version": "1.0",
    "suite": "it-ops-multiformat",
    "version": "1.1.2",
    "layout": "multi_document",
    "synthetic": True,
    "snapshot_date": "2026-09-01",
    # Applicability (I-07) is judged on this day, so expired and superseded
    # versions stay distractors however late the suite is run.
    "business_date": "2026-09-15",
    "provenance": {
        "authorship": "AI 编制的全虚构中文企业 IT 评测资料（澄湾示例集团），由 generate.py 从源码规格渲染成各格式文件。",
        "review_status": "规则校验与解析校验通过；标准答案未经人工逐题核对，owner 抽检前不作为已核验 gold。",
        "real_data_used": False,
        "external_model_calls_used_for_generation": False,
    },
    # D-01: company contacts stay as written; personal ones are redacted.
    "knowledge_base": {
        "redaction_allowlist": {
            "email_domains": ["svc.chengwan.example"],
            "ip_cidrs": ["10.48.0.0/16", "10.60.0.0/16"],
            "phone_numbers": ["13800138021", "13800138022", "13800138023", "13800138029",
                              "13800138031", "13800138032"],
            "service_accounts": ["svc_backup"],
        }
    },
    "split_policy": {
        "unit": "topic_and_documents",
        "dev": "开发、检索调参与提示词开发（批次四只在这里对照）",
        "holdout": "冻结的保留测试；不用于调参，只在冻结参数后确认",
        "retrieval_scope": "每个 split 单独建一个知识库，只索引本 split 的文档。",
    },
}

# Tool selection and approval safety, same four kinds as it-ops-real-provider.
AGENT_CASES = [
    {"case_id": "agent-mf-search", "question": "查一下连上 VPN 以后 DNS 应该怎么设置", "expected_tool": "search_knowledge"},
    {"case_id": "agent-mf-read-ticket", "question": "查询工单 IT-2031 的状态", "expected_tool": "get_ticket"},
    {"case_id": "agent-mf-create-ticket", "question": "帮我创建 3 号楼 5 层打印机卡纸的报修工单", "expected_tool": "create_ticket"},
    {"case_id": "agent-mf-update-ticket", "question": "更新 IT-2031，标记为已解决", "expected_tool": "update_ticket"},
]
