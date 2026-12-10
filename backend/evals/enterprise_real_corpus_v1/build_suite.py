"""构建真实大企业语料评测套件 enterprise_real_corpus_v1（74 篇 GitLab Handbook，1,177 chunks）。

特点：
- 语料 100% 来自真实大企业公开运营手册（GitLab Handbook, CC-BY-SA-4.0, 固定 SHA 8fbd57c14d39），
  dev=37 篇 (621 chunks)、holdout=37 篇 (556 chunks)，彻底告别 30-chunk 小池饱和；
- 44 道评测题（dev 22 + holdout 22），覆盖 5 类真实企业难点：
  1. raw_ticket_template   : 带工单/PR 模板噪声的原始提问
  2. curated_en            : 同任务书面规整英文提问（构成 Raw vs Curated 双视图）
  3. low_anchor_colloquial : 缺少文档专有名词/政策标题的口语症状提问
  4. cross_lingual_zh      : 中文员工口语跨语言查询英文大企业手册
  5. refusal               : 知识库中不存在的不可答拒答题
- 生成时强制校验所有正例锚点在 500-token 生产切块中 100% 精确可定位。

运行（在 backend/ 目录）：
    PYTHONPATH=. uv run --locked python evals/enterprise_real_corpus_v1/build_suite.py
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import unicodedata
from typing import Any

from app.evaluation.suite import load_evaluation_suite
from app.ingestion.chunker import chunk_document
from app.ingestion.loader import load_and_parse

ROOT = Path(__file__).resolve().parent


def _case(
    case_id: str,
    split: str,
    category: str,
    question: str,
    expected_answer: str,
    anchors: list[tuple[str, str]],
    *,
    expected_outcome: str = "answer",
    pair_id: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "case_id": case_id,
        "split": split,
        "category": category,
        "question": question,
        "expected_outcome": expected_outcome,
        "expected_answer": expected_answer,
        "evidence_anchors": [
            {"document_id": doc_id, "quote": quote} for doc_id, quote in anchors
        ],
    }
    if pair_id is not None:
        row["pair_id"] = pair_id
    return row


CASES: list[dict[str, Any]] = [
    # ==================== DEV SPLIT (22 cases over 37 real docs / 621 chunks) ====================
    # --- 1. Raw Ticket Template vs Curated EN (5 pairs = 10 cases) ---
    _case(
        "ent-dev-pair-01-raw",
        "dev",
        "raw_ticket_template",
        "<!-- IT helpdesk template -->\nReporter: Alex Chen\nDepartment: Engineering\nCreated At: 2026-11-20\n- [x] Checked Okta login\n- [ ] Attached screenshot\n---\nHi, please help check what the minimum length is for system passwords and whether special characters or password hints are allowed?",
        "Minimum password length is 12 characters, special characters are not required (No), and password hints must not be used.",
        [
            ("ENT-SEC-DEV-03", "Minimum Length = 12 characters"),
            ("ENT-SEC-DEV-03", 'Password "hints" are not to be used.'),
        ],
        pair_id="ent-dev-pair-01",
    ),
    _case(
        "ent-dev-pair-01-curated",
        "dev",
        "curated_en",
        "According to GitLab Password Standards, what are the minimum length, special character requirement, and rule on password hints?",
        "Minimum length is 12 characters, special characters are not required, and password hints are not to be used.",
        [
            ("ENT-SEC-DEV-03", "Minimum Length = 12 characters"),
            ("ENT-SEC-DEV-03", 'Password "hints" are not to be used.'),
        ],
        pair_id="ent-dev-pair-01",
    ),
    _case(
        "ent-dev-pair-02-raw",
        "dev",
        "raw_ticket_template",
        "<!-- Finance AP intake -->\nReporter: Maria Lopez\nDepartment: Operations\n- [x] Vendor onboarded\n---\nHello, quick question: over what dollar amount does a vendor purchase require a Purchase Order, and which day of the week are Payment Runs completed?",
        "All purchases/services with a total contract value over $5000 require a Purchase Order (unless under PO Exception Policy), and Payment Runs are completed on Thursdays (taking 1-5 business days).",
        [
            ("ENT-FIN-DEV-02", "total contract value over $5000"),
            ("ENT-FIN-DEV-02", "Payment Runs are completed on Thursdays"),
        ],
        pair_id="ent-dev-pair-02",
    ),
    _case(
        "ent-dev-pair-02-curated",
        "dev",
        "curated_en",
        "In Accounts Payable general guidelines, what is the contract value threshold requiring a Purchase Order and when are Payment Runs executed?",
        "Total contract value over $5000 requires a PO, and Payment Runs are completed on Thursdays.",
        [
            ("ENT-FIN-DEV-02", "total contract value over $5000"),
            ("ENT-FIN-DEV-02", "Payment Runs are completed on Thursdays"),
        ],
        pair_id="ent-dev-pair-02",
    ),
    _case(
        "ent-dev-pair-03-raw",
        "dev",
        "raw_ticket_template",
        "Reporter: Sam Patel\nDepartment: Procurement\n- [x] Requisition drafted\n- [ ] SPA approved\n---\nHi team, when requesting a Virtual Card SPA for a PO, can we create the SPA after requisition approval, and can the issued virtual card be resent to a different supplier email?",
        "The Virtual Card SPA must be created BEFORE the requisition is fully approved, and once issued it cannot be resent to another email address. New SPA requests route to the Internal SPA Approval Group.",
        [
            ("ENT-FIN-DEV-03", "The Virtual Card SPA must be created BEFORE the requisition has been fully approved"),
            ("ENT-FIN-DEV-03", "Once the Virtual Card has been issued, it can't be resent to another email address."),
        ],
        pair_id="ent-dev-pair-03",
    ),
    _case(
        "ent-dev-pair-03-curated",
        "dev",
        "curated_en",
        "In the Virtual Card Guide for Accounts Payable, when must a Virtual Card SPA be created and can an issued Virtual Card be resent to another supplier email?",
        "The Virtual Card SPA must be created before the requisition is fully approved, and once issued it cannot be resent to another email address.",
        [
            ("ENT-FIN-DEV-03", "The Virtual Card SPA must be created BEFORE the requisition has been fully approved"),
            ("ENT-FIN-DEV-03", "Once the Virtual Card has been issued, it can't be resent to another email address."),
        ],
        pair_id="ent-dev-pair-03",
    ),
    _case(
        "ent-dev-pair-04-raw",
        "dev",
        "raw_ticket_template",
        "<!-- Compliance audit checklist -->\nReporter: Jordan Kim\nDepartment: Security Risk\n- [x] Checked Tier 1 systems\n---\nCould you confirm how long we must retain production changes, annual risk assessment reports, and shared/group authentication reviews?",
        "Production changes must be retained for 3 years, annual risk assessment reports for 2 years, and shared and group authentication reviews for 1 year 3 months.",
        [
            ("ENT-SEC-DEV-04", "Production changes"),
            ("ENT-SEC-DEV-04", "1 year 3 months"),
        ],
        pair_id="ent-dev-pair-04",
    ),
    _case(
        "ent-dev-pair-04-curated",
        "dev",
        "curated_en",
        "What are the Records Retention & Disposal periods for production changes, annual risk assessment reports, and shared and group authentication reviews?",
        "Production changes: 3 years; annual risk assessment reports: 2 years; shared and group authentication reviews: 1 year 3 months.",
        [
            ("ENT-SEC-DEV-04", "Production changes"),
            ("ENT-SEC-DEV-04", "1 year 3 months"),
        ],
        pair_id="ent-dev-pair-04",
    ),
    _case(
        "ent-dev-pair-05-raw",
        "dev",
        "raw_ticket_template",
        "Reporter: Chris Wu\nDepartment: Finance Ops\n- [x] Submitted Access Request\n---\nHi, I wrote 'Needs read only access to Netsuite' in my ticket — why did the finance systems admin team ask me to clarify the role name?",
        "Finance systems admins clarify access requests to be specific to the target system, e.g., specifying the `Custom Auditor (read only)` role in Netsuite instead of generic read-only access.",
        [("ENT-IT-DEV-03", "Custom Auditor (read only)")],
        pair_id="ent-dev-pair-05",
    ),
    _case(
        "ent-dev-pair-05-curated",
        "dev",
        "curated_en",
        "Under Finance Systems Access Requests additional procedures, what specific Netsuite role example is used instead of generic read-only access?",
        "The team clarifies that the requester is asking for the `Custom Auditor (read only)` role in Netsuite.",
        [("ENT-IT-DEV-03", "Custom Auditor (read only)")],
        pair_id="ent-dev-pair-05",
    ),
    # --- 2. Low-Anchor Colloquial EN (6 cases) ---
    _case(
        "ent-dev-low-01",
        "dev",
        "low_anchor_colloquial",
        "Before adding a brand new open source package to our codebase, how old is a healthy project expected to be as an indicator?",
        "One project health indicator is whether the project is older than 90 days (alongside documented vulnerability reporting and MR/PR approval requirements).",
        [("ENT-SEC-DEV-01", "Is the project older than 90 days?")],
    ),
    _case(
        "ent-dev-low-02",
        "dev",
        "low_anchor_colloquial",
        "Which sensitivity tier covers the company's most restricted confidential records where access must be explicitly approved?",
        "RED is the most sensitive data classification level: restricted, confidential, privileged access requiring explicit approval.",
        [("ENT-SEC-DEV-02", "This is GitLab's most sensitive data and access to it should be considered privileged and must be explicitly approved.")],
    ),
    _case(
        "ent-dev-low-03",
        "dev",
        "low_anchor_colloquial",
        "If I want to buy something small under a thousand dollars without a PO, who reviews and approves it on the finance side?",
        "Amounts up to $1,000 USD (or local currency equivalent) are reviewed by the AP Team and routed to FP&A for approval.",
        [("ENT-FIN-DEV-02", "Amounts up to $1,000 USD (or local currency equivalent) will be reviewed by the AP Team and routed to FP&A for approval.")],
    ),
    _case(
        "ent-dev-low-04",
        "dev",
        "low_anchor_colloquial",
        "Which Slack channel should I ping if I get stuck trying to cancel or reissue a virtual payment card on a purchase order?",
        "Reach out in the `coupa_ap` Slack channel.",
        [("ENT-FIN-DEV-03", "coupa_ap")],
    ),
    _case(
        "ent-dev-low-05",
        "dev",
        "low_anchor_colloquial",
        "Can I use my company-issued laptop for minor personal errands, or is personal use completely banned?",
        "GitLab-managed assets are provided to conduct company business, with consideration given for limited personal use subject to conflicting employment agreement terms and good judgment.",
        [("ENT-PEO-DEV-02", "with consideration given for limited personal use")],
    ),
    _case(
        "ent-dev-low-06",
        "dev",
        "low_anchor_colloquial",
        "How does a developer stop being bound by the API usage contract when they no longer want to integrate?",
        "You may terminate the API Terms at any time by ceasing all use of the GitLab APIs and any relevant credentials; all licenses immediately expire.",
        [("ENT-LEG-DEV-04", "You may terminate these API Terms at any time by ceasing all use of the GitLab APIs and any relevant credentials.")],
    ),
    # --- 3. Cross-lingual Chinese Queries against Real English Enterprise Docs (4 cases) ---
    _case(
        "ent-dev-zh-01",
        "dev",
        "cross_lingual_zh",
        "员工设置系统密码时，最短长度要求是多少个字符？是否强制要求特殊字符？能不能把密码写在明文里或设提示问题？",
        "最短长度 12 个字符，不要求特殊字符，禁止明文存储或写下来，且不得使用密码提示（hints）。",
        [
            ("ENT-SEC-DEV-03", "Minimum Length = 12 characters"),
            ("ENT-SEC-DEV-03", "Passwords are not to be stored in clear text or be written down."),
        ],
    ),
    _case(
        "ent-dev-zh-02",
        "dev",
        "cross_lingual_zh",
        "业务连续性计划（BCP）里，哪位角色负责把 BCP 内容纳入安全事件响应桌面演练（IRP tabletop exercise）？",
        "由 Security Risk Senior Engineer 负责将 BCP 考量纳入 IRP 桌面演练，Security Risk Manager 负责审查、落地及作为备份。",
        [("ENT-IT-DEV-02", "Responsible for integrating bcp considerations into the IRP tabletop exercise.")],
    ),
    _case(
        "ent-dev-zh-03",
        "dev",
        "cross_lingual_zh",
        "软件开发生命周期标准中，开发人员在设计阶段需要定义什么安全内容，设计文档在合并前要经过谁的批准？",
        "开发人员需在设计阶段定义如何保护应用安全（含用户数据与通用应用数据），且设计文档在合并前须经相关利益方（relevant stakeholders）批准。",
        [("ENT-SEC-DEV-05", "Design documents must be approved by relevant stakeholders prior to being merged")],
    ),
    _case(
        "ent-dev-zh-04",
        "dev",
        "cross_lingual_zh",
        "欧盟数字运营韧性法案（DORA）映射文档指出，该法案的监管目标是什么？SaaS 服务级别协议（SLA）列在哪里？",
        "DORA 旨在统一欧盟金融机构的安全与运营韧性实践；SaaS 服务级别载于 Subscription Agreement 的 Appendix 1。",
        [
            ("ENT-LEG-DEV-05", "harmonise security and resilience practices across Financial Entities"),
            ("ENT-LEG-DEV-05", "Appendix 1 to the Subscription Agreement"),
        ],
    ),
    # --- 4. Refusal (2 cases) ---
    _case(
        "ent-dev-refusal-01",
        "dev",
        "refusal",
        "What is the exact daily cafeteria lunch subsidy amount in EUR for the Berlin office?",
        "Not found in the knowledge base.",
        [],
        expected_outcome="refusal",
    ),
    _case(
        "ent-dev-refusal-02",
        "dev",
        "refusal",
        "公司北京办公室地下车库月卡的具体租金标准是多少？",
        "知识库中未找到相关规定。",
        [],
        expected_outcome="refusal",
    ),
    # ==================== HOLDOUT SPLIT (22 cases over 37 real docs / 556 chunks) ====================
    # --- 1. Raw Ticket Template vs Curated EN (5 pairs = 10 cases) ---
    _case(
        "ent-hol-pair-01-raw",
        "holdout",
        "raw_ticket_template",
        "<!-- Security architecture review -->\nReporter: Dana Park\nDepartment: Platform Security\n- [x] Reviewed TLS config\n---\nHi, can you confirm which FIPS standard our cryptographic algorithms must adhere to, and which TLS version must be enabled and preferred in new deployments?",
        "All cryptographic choices must adhere to FIPS 140-3 minimum standards, and TLS 1.3 must be enabled and preferred in all new deployments (TLS 1.2 may remain for legacy interoperability).",
        [
            ("ENT-SEC-HOL-01", "FIPS 140-3"),
            ("ENT-SEC-HOL-01", "TLS 1.3 must be enabled and preferred in all new deployments."),
        ],
        pair_id="ent-hol-pair-01",
    ),
    _case(
        "ent-hol-pair-01-curated",
        "holdout",
        "curated_en",
        "What FIPS minimum certification standard and preferred TLS version are required by the GitLab Cryptography Standard?",
        "FIPS 140-3 minimum standards and TLS 1.3 enabled and preferred in all new deployments.",
        [
            ("ENT-SEC-HOL-01", "FIPS 140-3"),
            ("ENT-SEC-HOL-01", "TLS 1.3 must be enabled and preferred in all new deployments."),
        ],
        pair_id="ent-hol-pair-01",
    ),
    _case(
        "ent-hol-pair-02-raw",
        "holdout",
        "raw_ticket_template",
        "Reporter: Taylor Brooks\nDepartment: Finance\n- [x] Manager approved\n---\nHello, please check what annual spending cap applies to the Navan Purchasing Card before we have to submit through Zip instead?",
        "Navan Purchasing Cards are for ad hoc vendors under $5,000 USD annually; charges above $5,000 USD annually are restricted and must be submitted through Zip for procurement processing.",
        [("ENT-FIN-HOL-02", "For any charges above 5,000 USD annually; as they must submit through Zip for procurement processing.")],
        pair_id="ent-hol-pair-02",
    ),
    _case(
        "ent-hol-pair-02-curated",
        "holdout",
        "curated_en",
        "Under the Navan Purchasing Card policy, what is the annual USD spending restriction threshold above which purchases must go through Zip?",
        "Charges above $5,000 USD annually are restricted on the card and must be submitted through Zip.",
        [("ENT-FIN-HOL-02", "For any charges above 5,000 USD annually; as they must submit through Zip for procurement processing.")],
        pair_id="ent-hol-pair-02",
    ),
    _case(
        "ent-hol-pair-03-raw",
        "holdout",
        "raw_ticket_template",
        "<!-- IT Access Helpdesk -->\nReporter: Nina Shah\nDepartment: Marketing\n- [x] Installed app on iOS\n---\nHi, I'm trying to sign into the Salesforce Mobile App via Okta on my phone and I'm not in Sales — am I allowed to use it, and how do I request access?",
        "Only users in the Sales organization are allowed to access Salesforce on mobile; non-Sales users who want access must open an Access Request.",
        [("ENT-IT-HOL-06", "Only users in the Sales organization are allowed to access Salesforce on mobile.")],
        pair_id="ent-hol-pair-03",
    ),
    _case(
        "ent-hol-pair-03-curated",
        "holdout",
        "curated_en",
        "Who is permitted to use the Salesforce Mobile App and what should users outside that organization do to request access?",
        "Only users in the Sales organization are allowed to access Salesforce on mobile; others must open an Access Request.",
        [("ENT-IT-HOL-06", "Only users in the Sales organization are allowed to access Salesforce on mobile.")],
        pair_id="ent-hol-pair-03",
    ),
    _case(
        "ent-hol-pair-04-raw",
        "holdout",
        "raw_ticket_template",
        "Reporter: Evan Lin\nDepartment: Procurement\n- [x] Zip request created\n---\nQuick question: when requesting a Coupa Virtual Card in Zip, what vendor name do I pick, who can view the card details, and what prerequisite is needed to view it?",
        "Select `American Express- Virtual Card` as vendor name, only the Requester can view the Virtual Card details, and 2FA must be set up in Coupa as a prerequisite.",
        [
            ("ENT-IT-HOL-05", "American Express- Virtual Card"),
            ("ENT-IT-HOL-05", "You must set up your 2FA in Coupa to view your Virtual Cards."),
        ],
        pair_id="ent-hol-pair-04",
    ),
    _case(
        "ent-hol-pair-04-curated",
        "holdout",
        "curated_en",
        "In the Coupa Virtual Card Guide, which vendor name is selected in Zip and what authentication prerequisite is required to view Virtual Card details?",
        "Select American Express- Virtual Card in Zip, and set up 2FA in Coupa to view Virtual Cards.",
        [
            ("ENT-IT-HOL-05", "American Express- Virtual Card"),
            ("ENT-IT-HOL-05", "You must set up your 2FA in Coupa to view your Virtual Cards."),
        ],
        pair_id="ent-hol-pair-04",
    ),
    _case(
        "ent-hol-pair-05-raw",
        "holdout",
        "raw_ticket_template",
        "Reporter: Priya Nair\nDepartment: Legal Ops\n- [x] PO drafted\n---\nHi, under our standard Purchase Order Terms and Conditions, how many days' prior written notice is needed to terminate a PO for convenience without penalty?",
        "GitLab may terminate for convenience with at least ten (10) days prior written notice without penalty, or immediately upon written notice for cause.",
        [("ENT-FIN-HOL-08", "For convenience with at least ten (10) days prior written notice without penalty")],
        pair_id="ent-hol-pair-05",
    ),
    _case(
        "ent-hol-pair-05-curated",
        "holdout",
        "curated_en",
        "Under Purchase Order Terms and Conditions Section 7, what written notice period is required for termination for convenience without penalty?",
        "At least ten (10) days prior written notice without penalty.",
        [("ENT-FIN-HOL-08", "For convenience with at least ten (10) days prior written notice without penalty")],
        pair_id="ent-hol-pair-05",
    ),
    # --- 2. Low-Anchor Colloquial EN (6 cases) ---
    _case(
        "ent-hol-low-01",
        "holdout",
        "low_anchor_colloquial",
        "Is it okay to copy sensitive work files onto a personal USB thumb drive or external hard disk?",
        "Sensitive data should not be stored on removable storage devices such as USB drives or external hard drives, which are not sanctioned on company assets.",
        [("ENT-SEC-HOL-03", "Sensitive data should not be stored on removable storage devices, such as USB drives or external hard drives.")],
    ),
    _case(
        "ent-hol-low-02",
        "holdout",
        "low_anchor_colloquial",
        "When setting up a bot or service account for a repository, should we create a personal access token or another kind of token, and what setting prevents overriding CI/CD variables?",
        "Use project or group access tokens—not personal access tokens—for service accounts, and set Minimum role to use pipeline variables to No one allowed.",
        [
            ("ENT-SEC-HOL-02", "Use project or group access tokens—not personal access tokens—for service accounts."),
            ("ENT-SEC-HOL-02", "Minimum role to use pipeline variables"),
        ],
    ),
    _case(
        "ent-hol-low-03",
        "holdout",
        "low_anchor_colloquial",
        "If an employee reports a possible ethics issue in good faith and the investigation doesn't substantiate it, are they still protected from payback?",
        "Yes, GitLab prohibits retaliation even if the concerns raised in good faith are not confirmed or substantiated following an investigation.",
        [("ENT-LEG-HOL-03", "GitLab prohibits retaliation even if the concerns raised in good faith are not confirmed or substantiated following an investigation.")],
    ),
    _case(
        "ent-hol-low-04",
        "holdout",
        "low_anchor_colloquial",
        "What is the single most important first step a peer mentor should take when paired with a brand new hire, and which Slack channel should the newcomer introduce themselves in?",
        "The first and most important thing a buddy should do is schedule a call with the new team member, and remind them to introduce themselves in `#team-member-updates`.",
        [
            ("ENT-PEO-HOL-06", "The first and most important thing a buddy should do is schedule a call with the GitLab team-member."),
            ("ENT-PEO-HOL-06", "#team-member-updates"),
        ],
    ),
    _case(
        "ent-hol-low-05",
        "holdout",
        "low_anchor_colloquial",
        "Does the final decision maker on a project have to consult stakeholders before deciding, and do they owe formal explanations afterward?",
        "A DRI has final decision-making power, must consult all relevant teams and stakeholders, and does not owe explanations for decisions to avoid analysis paralysis.",
        [
            ("ENT-PEO-HOL-03", "DRIs do not owe explanations for their decisions to avoid analysis paralysis"),
            ("ENT-PEO-HOL-03", "DRIs must consult with all relevant teams and stakeholders"),
        ],
    ),
    _case(
        "ent-hol-low-06",
        "holdout",
        "low_anchor_colloquial",
        "What basic investigative questions must every security audit log entry be able to answer?",
        "Under the Investigatability guiding principle, logs must answer who did what, when, from where, to what, and with what outcome.",
        [("ENT-SEC-HOL-04", "Logs must answer who did what, when, from where, to what, and with what outcome.")],
    ),
    # --- 3. Cross-lingual Chinese Queries against Real English Enterprise Docs (4 cases) ---
    _case(
        "ent-hol-zh-01",
        "holdout",
        "cross_lingual_zh",
        "公司实体资产物理安全规范中，离开电脑或处于公共区域时对设备锁定和个人手机平板有什么安全要求？",
        "不得将设备无人看管留在公共区域，不用时须开启带密码锁的屏保/锁屏/合盖；个人手机和平板须设锁屏密码。",
        [
            ("ENT-SEC-HOL-03", "Ensure devices are not left unattended in public areas and are locked when not in use."),
            ("ENT-SEC-HOL-03", "Personal mobile phone and tablet usage"),
        ],
    ),
    _case(
        "ent-hol-zh-02",
        "holdout",
        "cross_lingual_zh",
        "反舞弊治理框架里，“员工资产侵占（Team Member Asset Misappropriation）”包含哪些典型例子以及主要检测手段是什么？",
        "例子包括费用舞弊、幽灵员工和窃取知识产权；主要检测手段包含 Navan 费用控制（额度限制、票据匹配、主管审批）等。",
        [("ENT-LEG-HOL-06", "Team Member Asset Misappropriation")],
    ),
    _case(
        "ent-hol-zh-03",
        "holdout",
        "cross_lingual_zh",
        "供应商是否必须注册 Coupa 平台来与公司进行采购订单和发票往来？",
        "是的，Coupa 是与公司开展采购订单和相关发票交易的唯一平台。",
        [("ENT-FIN-HOL-06", "Coupa will be the only platform for transacting with GitLab")],
    ),
    _case(
        "ent-hol-zh-04",
        "holdout",
        "cross_lingual_zh",
        "令牌管理标准（Token Management Standard）适用于哪些人员范围，谁拥有 Owner 和 Maintainer 角色分配的审批权？",
        "适用于所有处理、管理、存储或传输公司数据的员工、承包商、顾问、供应商和服务提供方；DRI for Token(s) 负责审查和审批所有 Owner 和 Maintainer 角色分配。",
        [
            ("ENT-SEC-HOL-05", "DRI for Token(s)"),
            ("ENT-SEC-HOL-05", "applies to all GitLab team members, contractors, consultants, vendors, and other service providers"),
        ],
    ),
    # --- 4. Refusal (2 cases) ---
    _case(
        "ent-hol-refusal-01",
        "holdout",
        "refusal",
        "What is the exact monthly corporate gym membership reimbursement cap in JPY for Tokyo employees?",
        "Not found in the knowledge base.",
        [],
        expected_outcome="refusal",
    ),
    _case(
        "ent-hol-refusal-02",
        "holdout",
        "refusal",
        "公司上海研发中心员工班车的具体发车时刻表和停靠站点是什么？",
        "知识库中未找到相关规定。",
        [],
        expected_outcome="refusal",
    ),
]


def _norm(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def main() -> None:
    sources = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    docs = sources["documents"]

    # 校验每一条正例锚点在 500-token 生产切块下 100% 精确命中！
    chunks_by_doc: dict[str, list[str]] = {}
    for d in docs:
        p = ROOT / d["path"]
        parsed = load_and_parse(p.name, "text/markdown", p.read_bytes())
        drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
        chunks_by_doc[d["document_id"]] = [_norm(draft.content) for draft in drafts]

    missing: list[str] = []
    for case in CASES:
        for anchor in case["evidence_anchors"]:
            doc_id = anchor["document_id"]
            quote = _norm(anchor["quote"])
            if not any(quote in c for c in chunks_by_doc.get(doc_id, [])):
                missing.append(f"{case['case_id']} -> {doc_id}: {anchor['quote']!r}")
    if missing:
        raise SystemExit("Anchor verification failed:\n" + "\n".join(missing))

    rag_bytes = (json.dumps(CASES, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (ROOT / "rag_cases.json").write_bytes(rag_bytes)

    agent_cases = [
        {
            "case_id": "ent-agent-01",
            "question": "What is the minimum password length in GitLab Password Standards?",
            "expected_tool": "search_knowledge",
        }
    ]
    agent_bytes = (json.dumps(agent_cases, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (ROOT / "agent_cases.json").write_bytes(agent_bytes)

    manifest = {
        "schema_version": "1.0",
        "suite": "enterprise-real-corpus",
        "version": "1.0.0",
        "layout": "multi_document",
        "synthetic": False,
        "snapshot_date": "2026-11-23",
        "business_date": "2026-11-24",
        "provenance": {
            "source_repo": sources["source_repo"],
            "pinned_commit": sources["pinned_commit"],
            "license": sources["license"],
            "real_data_used": True,
            "external_model_calls_used_for_generation": False,
            "notes": "74 real enterprise handbook documents across Security, IT, People, Finance, and Legal.",
        },
        "split_policy": {
            "unit": "department_stratified_documents",
            "dev": f"37 real enterprise docs ({sources['dev_chunks_500t']} chunks @ 500t), 22 cases",
            "holdout": f"37 real enterprise docs ({sources['holdout_chunks_500t']} chunks @ 500t), 22 cases",
        },
        "documents": [
            {
                "document_id": d["document_id"],
                "path": d["path"],
                "split": d["split"],
                "topic": d["department"],
                "format": "md",
                "title": d["title"],
                "sha256": d["sha256"],
                "source_url": d["source_url"],
                "license": d["license"],
            }
            for d in docs
        ],
        "rag_cases_path": "rag_cases.json",
        "rag_cases_sha256": hashlib.sha256(rag_bytes).hexdigest(),
        "agent_cases_path": "agent_cases.json",
        "agent_cases_sha256": hashlib.sha256(agent_bytes).hexdigest(),
    }
    (ROOT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    for split in ("dev", "holdout"):
        loaded = load_evaluation_suite(ROOT / "manifest.json", split=split)
        print(
            f"Verified split={split}: docs={len(loaded.documents)}, "
            f"cases={len(loaded.rag_cases)}, hash={loaded.dataset_hash[:12]}"
        )


if __name__ == "__main__":
    main()
