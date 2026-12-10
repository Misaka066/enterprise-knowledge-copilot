"""生成防饱和检索压力评测套件 it_ops_lexical_stress_v1（R-105）。

设计目标（对照 arXiv:2611.20455）：
1. 保持 it_ops_multiformat_v1 (v1.1.2) 受保护基线不动，独立承载高区分度压力测试；
2. 覆盖 4 类既有饱和套件未充分测到的检索难点：
   - 共享导言污染：每份制度文档开头含相似高频总则，检验 R-101 摘录污染；
   - 模板/口语噪音双视图（Raw vs Curated）：同一需求配对测试工单模板头、复选框、HTML 注释对词法的冲击（R-102）；
   - 跨段词共现长章节：查询词分散在同一章节不同切片，检验 R-103 章节级 BM25；
   - 低锚点口语症状题 + 目录/修订诱饵文档：检验 R-104 语料感知术语锚点与抗诱饵能力。

运行（在 backend/ 目录）：
    PYTHONPATH=. uv run --locked python evals/it_ops_lexical_stress_v1/generate.py
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent

COMMON_PREAMBLE = (
    "本制度适用于澄湾示例集团全体正式员工、实习生及外包人员。"
    "涉及账号申请、系统故障排查、审批流程、信息安全规范与 IT 服务台工单处理的事项，"
    "均须通过企业统一门户提交申请并遵循本规范执行。如有疑问请联系 IT 服务台值班工程师，"
    "服务台将在工作时间内按照流程协助处理与升级。"
)


def _doc(
    document_id: str,
    split: str,
    topic: str,
    title: str,
    sections: list[tuple[str, list[str]]],
    *,
    is_distractor: bool = False,
) -> dict[str, Any]:
    lines = [f"# {title}", "", "## 总则与适用范围", "", COMMON_PREAMBLE, ""]
    for heading, paragraphs in sections:
        lines.append(f"## {heading}")
        lines.append("")
        for para in paragraphs:
            lines.append(para)
            lines.append("")
    content = "\n".join(lines).strip() + "\n"
    return {
        "document_id": document_id,
        "split": split,
        "topic": topic,
        "title": title,
        "is_distractor": is_distractor,
        "content": content,
    }


DOCUMENTS: list[dict[str, Any]] = [
    # ---------- DEV SPLIT (10 docs: 8 core + 2 distractors) ----------
    _doc(
        "STRESS-DEV-VPN-OVERSEAS",
        "dev",
        "海外远程接入与VPN排障",
        "Orion-SSL-VPN 跨境远程接入与错误码排障手册",
        [
            (
                "海外出差跨境接入前置条件",
                [
                    "员工赴境外或海外出差期间如需连接公司内网资源，须至少提前 2 个工作日通过安全中心提交跨境白名单登记，并绑定硬件动态令牌 TOTP。",
                    "跨境通道仅允许使用公司统一配发的托管笔记本接入，个人手机热点或未受控终端将被网关自动拦截并记录安全审计事件。",
                    "为避免跨境链路丢包导致会话频繁中断，海外接入必须手动将线路区域切换为 SG-Relay 或 EU-Relay 专用中继节点，不得沿用默认华东直连入口。",
                    "如海外访问期间客户端弹出错误码 ERR_619 或提示根证书链校验失败，请先执行命令行工具 orion-cert-refresh --force 重新拉取内部 CA 根证书，再切换至 TCP-443 备用隧道重连。",
                ],
            ),
            (
                "双因素认证锁定解锁步骤",
                [
                    "连续输错动态口令 5 次将触发 Orion-SSO 账号自动锁定 30 分钟；如需紧急解锁，请致电安全响应专线并在身份核验后由值班员执行自助重置。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-SOFTWARE-PERM",
        "dev",
        "终端软件安装与提权",
        "受控终端软件安装与临时管理员提权规范",
        [
            (
                "非商店软件临时提权申请",
                [
                    "研发与测试人员在新领用办公电脑上安装未上架企业软件商店的本地编译工具时，操作系统会拦截并提示错误码 ERR_4032（受限执行策略拒绝）。",
                    "请勿尝试卸载终端防护代理；正确做法是在自助门户打开《临时本地提权单（Form-UAC-09）》，填写安装包 SHA256 校验值与业务用途，经直属主管审批后下发 2 小时一次性提权令牌。",
                    "超过 2 小时后本地管理员权限自动回收，已批准的二进制哈希会被写入白名单 180 天，无需重复审批。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-BASTION-DB",
        "dev",
        "生产堡垒机与只读查询",
        "Bastion-GW 堡垒机与生产数据库只读授权指引",
        [
            (
                "生产库只读权限分级审批",
                [
                    "排查线上故障需要查询生产只读副本时，开发人员必须通过 Bastion-GW 堡垒机发起临时会话，禁止直连数据库内网 IP。",
                    "单次临时只读授权最长有效期为 4 小时，须同时经过研发负责人与 DBA 值班组双重确认；所有查询语句自动启用脱敏视图，禁止导出原始明细表。",
                    "若堡垒机终端会话长时间无操作超过 15 分钟，会话将触发空闲熔断（代码 IDLE_CUT_15），需重新通过 SSO 扫码续期。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-TRAVEL-TAXI",
        "dev",
        "差旅市内交通与报销",
        "差旅费与市内交通补贴报销细则",
        [
            (
                "加班打车与机场往返报销口径",
                [
                    "因紧急线上故障处理或常规研发发布导致工作日 21:30 之后下班的员工，可直接使用企业用车聚合账户打车回家，或凭电子发票与行程单在次月 5 个工作日内走 Pulse-Fin 费用模块报销。",
                    "往返机场或高铁站的市内交通费单程上限为 180 元，超出部分须附航班延误证明或深夜无公共交通说明并由部门总监特批。",
                    "跨城出差每日市内交通包干补贴标准为一线城市 100 元、其他城市 80 元；领取包干补贴的日期不得重复报销同日网约车发票。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-ONBOARD-LAPTOP",
        "dev",
        "新员工入职设备领用",
        "新入职员工办公设备领用与资产归档流程",
        [
            (
                "入职首日设备发放与签收",
                [
                    "新员工报到当日凭 HR 发放的入职报到单前往 B 座 3 层 IT 资产发放窗口（窗口编号 IT-ASSET-02）领取预装镜像的办公笔记本及配件。",
                    "研发岗默认配发 32GB 内存机型，非研发岗默认配发 16GB 内存机型；如需升级配置，须在入职前 3 个工作日由用人经理在 Asset-Portal 提交规格变更单。",
                    "设备签收后 24 小时内系统自动完成资产标签与员工工号绑定，如遇键盘或屏幕物理瑕疵可在 7 天内走零审批快速换机通道。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-MAIL-SYNC",
        "dev",
        "移动端邮箱与同步故障",
        "企业邮箱移动端配置与同步异常排查指南",
        [
            (
                "移动端收发卡顿与 SYNC_TIMEOUT_77 处理",
                [
                    "员工在个人手机上配置企业邮箱必须使用官方认证的 MailBox-Pro 客户端并开启设备锁屏密码，不再支持旧版 IMAP/POP3 明文协议。",
                    "若移动端持续转圈无法拉取新邮件并报错 SYNC_TIMEOUT_77，通常是因为企业密码近期变更导致 OAuth 刷新令牌失效，请在客户端设置中点击“清除本地缓存并重新登录 SSO”完成重建。",
                    "附件单封邮件发送上限为 50MB；超过 50MB 的大型资料请改用企业云盘生成带 7 天有效期的加密外链发送。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-WIFI-GUEST",
        "dev",
        "访客无线网络接入",
        "办公区访客无线网络 Guest-WiFi 临时授权制度",
        [
            (
                "外部来宾上网码生成与隔离规则",
                [
                    "外部客户或面试官到访期间，接待员工可在企业微信工作台“访客网络”小程序内为来宾生成单日有效的动态上网凭证，连接 SSID 为 ChengWan-Guest 的无线网络。",
                    "每个访客凭证最长有效 12 小时且仅限绑定 2 台终端，访客网段与办公内网严格物理隔离，禁止访问 GitLab、Jira 及内部财务系统。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-DEV-PRINT-BADGE",
        "dev",
        "漫游打印与门禁补卡",
        "办公区漫游打印与门禁卡挂失补办说明",
        [
            (
                "刷卡打印与门禁遗失应急处理",
                [
                    "全公司已启用安全漫游打印，电脑端提交打印任务后文件仅在打印队列暂存 24 小时，员工需持工牌在任意楼层复合机刷卡释放打印，超时未取自动销毁。",
                    "如工牌遗失，须第一时间在行政门户挂失冻结门禁权限，并前往 A 座 1 层前台领取临时访客卡；补办新工牌工本费为 30 元，3 个工作日内制作完成。",
                ],
            ),
        ],
    ),
    # 诱饵干扰文档 1：目录与修订日志（包含所有专有名词但无具体规则！）
    _doc(
        "STRESS-DEV-DISTRACTOR-INDEX",
        "dev",
        "制度目录与修订日志",
        "2026年 IT 管理制度汇编总目录与版本修订记录",
        [
            (
                "制度总目录索引",
                [
                    "本汇编收录以下现行文件索引：1. Orion-SSL-VPN 跨境远程接入与错误码排障手册（含 ERR_619、SG-Relay）；2. 受控终端软件安装与临时管理员提权规范（含 ERR_4032、Form-UAC-09）；3. Bastion-GW 堡垒机只读授权指引（含 IDLE_CUT_15）；4. 差旅费与市内交通补贴报销细则（含 Pulse-Fin）；5. 新入职员工办公设备领用流程（含 IT-ASSET-02）；6. 移动端邮箱同步排查指南（含 SYNC_TIMEOUT_77）；7. Guest-WiFi 访客网络与安全漫游打印说明。",
                ],
            ),
            (
                "季度修订日志",
                [
                    "2026-07-01：统一调整所有文档总则与申请流程说明；更新服务台值班联系方式；补充海外接入与终端提权章节编号。本目录仅作文件索引与版本留痕，具体办理标准与参数请以各正文制度为准。",
                ],
            ),
        ],
        is_distractor=True,
    ),
    # 诱饵干扰文档 2：通用工单提交模板（与原始报障模板高度词面重合！）
    _doc(
        "STRESS-DEV-DISTRACTOR-TEMPLATE",
        "dev",
        "工单提交模板",
        "IT 服务台通用报障单填写模板与检查清单",
        [
            (
                "标准报障单字段模板",
                [
                    "提交 IT 工单时请参考以下通用字段：申请人、所属部门、工单编号、提交时间、联系邮箱、紧急程度与复现步骤。勾选检查清单：已重启电脑、已截图报错信息、已确认网络连接正常。",
                    "说明：本文件仅为报障表单填写格式示例，不包含具体 VPN、软件安装、邮箱同步、堡垒机或报销审批的业务处理规则。",
                ],
            ),
        ],
        is_distractor=True,
    ),
    # ---------- HOLDOUT SPLIT (8 docs: 6 core + 2 distractors) ----------
    _doc(
        "STRESS-HOLD-CODE-SECRET",
        "holdout",
        "代码仓库凭据泄漏应急",
        "GitLab 代码库密钥泄漏应急处置规范",
        [
            (
                "误提交密钥后的黄金 30 分钟处置",
                [
                    "若开发人员不慎将 API Key、私钥或数据库连接串推送至 GitLab 仓库，扫描引擎会触发告警码 SEC_LEAK_901 并自动冻结该仓库合并请求。",
                    "当事人必须在 30 分钟内首先吊销并轮换已暴露的线上凭据，随后提交安全事件单由 SecOps 协助使用 git-filter-repo 彻底清理历史提交对象，仅执行普通 git revert 不视为完成清除。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-HOLD-CLOUD-GPU",
        "holdout",
        "算力集群与GPU配额申请",
        "内部 AI 算力集群 GPU 配额申请与闲置回收规则",
        [
            (
                "项目级训练卡配额审批与闲置回收",
                [
                    "算法团队申请超过 4 张 A100/H800 训练卡时，需在 Compute-Hub 填写模型训练周期与预期产出，由技术委员会每逢周二与周四下午集中评审。",
                    "已分配的交互式开发容器若连续 48 小时 GPU 利用率低于 5%，调度器会发出预警并在第 72 小时触发自动回收（事件码 GPU_RECLAIM_72），本地临时盘数据将一并释放，请务必把检查点持久化至对象存储。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-HOLD-LEAVE-SICK",
        "holdout",
        "病假与医疗证明规则",
        "员工请休假与带薪病假审批管理办法",
        [
            (
                "全薪病假天数与医院证明门槛",
                [
                    "正式员工每自然年享有 6 天全薪病假，单次请病假不超过 1 天可在 Pulse-HR 直接提交免证明快速审批。",
                    "连续请病假达到或超过 2 个工作日，必须在返岗后 5 个工作日内补传二级及以上公立医院出具的诊断证明与挂号收费票据，逾期未补传系统将自动转为事假折算扣薪。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-HOLD-SHARED-DRIVE",
        "holdout",
        "部门共享盘权限与外发",
        "企业云盘部门空间权限与外部协作链接规范",
        [
            (
                "外部只读分享链接审批与水印策略",
                [
                    "向外部合作伙伴分享部门空间内受控文档时，必须启用“仅在线预览禁止下载”模式并叠加访问者手机号动态水印，链接最长有效期不得超过 14 天。",
                    "涉及财务报表、源码包或客户清单的外发链接（分类 L3 机密级）须额外经过信息安全官审批，审批通过后系统颁发一次性提取码。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-HOLD-OFFBOARD-HANDOVER",
        "holdout",
        "离职账号交接与邮箱保留",
        "员工离职 IT 权限注销与数据交接操作指引",
        [
            (
                "最后工作日权限回收与邮箱归档",
                [
                    "离职员工所有 SSO、VPN 与代码库写权限将在最后工作日 18:00 自动吊销，提前离岗者由 HRBP 触发即时冻结。",
                    "直属主管如需查阅离职人员历史工作邮件，应在离职前 3 个工作日发起《邮箱只读代管申请（Form-OFF-04）》，经法务合规复核后开通最长 90 天的只读归档视图。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-HOLD-MEETING-AV",
        "holdout",
        "视频会议室设备与外宾入会",
        "智能会议室投屏与跨组织视频会议保障指南",
        [
            (
                "无线投屏码异常与外宾入会限制",
                [
                    "大会议室无线投屏器如提示错误码 AV_PAIR_504（投屏配对超时），请确认笔记本已切换至办公内网而非访客网段，或改用桌面 Type-C 直连采集线。",
                    "超过 50 人的全员宣讲或外部客户线上发布会，须提前 1 个工作日预约音视频保障支持，由现场工程师开启双链路备份推流。",
                ],
            ),
        ],
    ),
    _doc(
        "STRESS-HOLD-DISTRACTOR-INDEX",
        "holdout",
        "保留集制度目录",
        "2026年研发与行政合规制度总览目录",
        [
            (
                "文件索引列表",
                [
                    "目录清单：GitLab 密钥泄漏处置（SEC_LEAK_901）、AI 算力集群 GPU 配额与回收（GPU_RECLAIM_72）、带薪病假管理（Pulse-HR）、企业云盘 L3 外链规范、离职权限注销与邮箱代管（Form-OFF-04）、会议室投屏（AV_PAIR_504）。本目录不包含操作细则，请查阅正文文档。",
                ],
            ),
        ],
        is_distractor=True,
    ),
    _doc(
        "STRESS-HOLD-DISTRACTOR-TEMPLATE",
        "holdout",
        "保留集工单模板",
        "研发运维服务请求通用模板与审批说明",
        [
            (
                "通用工单填写格式",
                [
                    "申请人、部门、所属项目组、提交时间、联系邮箱、紧急程度。检查清单：已阅读制度总则、已确认权限归属、已附上截图或日志。本模板不涉及具体业务细则。",
                ],
            ),
        ],
        is_distractor=True,
    ),
]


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
    suggested_lexical_anchors: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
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
        item["pair_id"] = pair_id
    if suggested_lexical_anchors:
        item["suggested_lexical_anchors"] = suggested_lexical_anchors
    return item


CASES: list[dict[str, Any]] = [
    # ========== DEV CASES (24) ==========
    # 1. Raw vs Curated 配对题（6 对 = 12 题）
    _case(
        "sd-pair-01-raw",
        "dev",
        "paired_raw_template",
        "<!-- 工单模板注释 -->\n申请人：李雷\n部门：海外业务部\n提交时间：2026-09-14\n- [x] 已重启电脑\n- [ ] 已截图报错\n---\n你好，请问一下我人在国外出差连不上公司内网了，一直弹证书验证不过还冒出 ERR_619，麻烦帮我查下怎么弄？",
        "执行 orion-cert-refresh --force 重新拉取内部 CA 根证书，并切换至 TCP-443 备用隧道及 SG-Relay/EU-Relay 中继节点重连。",
        [("STRESS-DEV-VPN-OVERSEAS", "orion-cert-refresh --force")],
        pair_id="dev-pair-01",
        suggested_lexical_anchors=["Orion-SSL-VPN", "ERR_619", "orion-cert-refresh", "TCP-443"],
    ),
    _case(
        "sd-pair-01-curated",
        "dev",
        "paired_curated",
        "海外接入 Orion-SSL-VPN 报错 ERR_619 或根证书校验失败时如何处理？",
        "执行 orion-cert-refresh --force 重新拉取内部 CA 根证书，并切换至 TCP-443 备用隧道重连。",
        [("STRESS-DEV-VPN-OVERSEAS", "orion-cert-refresh --force")],
        pair_id="dev-pair-01",
        suggested_lexical_anchors=["Orion-SSL-VPN", "ERR_619", "orion-cert-refresh"],
    ),
    _case(
        "sd-pair-02-raw",
        "dev",
        "paired_raw_template",
        "申请人：韩梅梅\n所属部门：基础架构组\n- [x] 已重启电脑\n---\n请问一下刚领的办公电脑装本地编译软件被拦截报错 ERR_4032，不能自己装怎么办？",
        "在自助门户提交《临时本地提权单（Form-UAC-09）》并填写安装包 SHA256 与用途，经直属主管审批后获得 2 小时一次性提权令牌。",
        [("STRESS-DEV-SOFTWARE-PERM", "Form-UAC-09")],
        pair_id="dev-pair-02",
        suggested_lexical_anchors=["ERR_4032", "Form-UAC-09", "临时本地提权单", "SHA256"],
    ),
    _case(
        "sd-pair-02-curated",
        "dev",
        "paired_curated",
        "受控终端安装非商店软件触发 ERR_4032 时如何申请临时管理员提权？",
        "在自助门户填写《临时本地提权单（Form-UAC-09）》，提供安装包 SHA256 与业务用途，直属主管审批后下发 2 小时令牌。",
        [("STRESS-DEV-SOFTWARE-PERM", "Form-UAC-09")],
        pair_id="dev-pair-02",
        suggested_lexical_anchors=["ERR_4032", "Form-UAC-09", "提权"],
    ),
    _case(
        "sd-pair-03-raw",
        "dev",
        "paired_raw_template",
        "申请人：王工\n部门：交易研发\n提交时间：2026-09-15\n- [x] 已确认网络连接正常\n---\n麻烦帮我查下线上查库会话一会儿不动就断掉提示 IDLE_CUT_15，还有临时只读权限最多能批几个小时？",
        "空闲超 15 分钟会触发 IDLE_CUT_15 熔断需重新 SSO 扫码续期；单次生产库临时只读授权最长 4 小时，须研发负责人和 DBA 值班组双重确认。",
        [
            ("STRESS-DEV-BASTION-DB", "单次临时只读授权最长有效期为 4 小时"),
            ("STRESS-DEV-BASTION-DB", "IDLE_CUT_15"),
        ],
        pair_id="dev-pair-03",
        suggested_lexical_anchors=["Bastion-GW", "IDLE_CUT_15", "只读授权"],
    ),
    _case(
        "sd-pair-03-curated",
        "dev",
        "paired_curated",
        "Bastion-GW 堡垒机生产数据库临时只读权限最长有效期和 IDLE_CUT_15 空闲熔断时长分别是多少？",
        "临时只读授权最长 4 小时；空闲超过 15 分钟触发 IDLE_CUT_15 熔断。",
        [
            ("STRESS-DEV-BASTION-DB", "单次临时只读授权最长有效期为 4 小时"),
            ("STRESS-DEV-BASTION-DB", "IDLE_CUT_15"),
        ],
        pair_id="dev-pair-03",
        suggested_lexical_anchors=["Bastion-GW", "IDLE_CUT_15", "只读副本"],
    ),
    _case(
        "sd-pair-04-raw",
        "dev",
        "paired_raw_template",
        "<!-- auto ticket -->\n申请人：赵敏\n部门：数据平台\n- [x] 已截图报错信息\n---\n您好，请问手机上公司邮箱一直转圈拉不到新邮件还提示 SYNC_TIMEOUT_77，怎么修好？",
        "在 MailBox-Pro 客户端设置中点击“清除本地缓存并重新登录 SSO”以重建因密码变更失效的 OAuth 刷新令牌。",
        [("STRESS-DEV-MAIL-SYNC", "SYNC_TIMEOUT_77")],
        pair_id="dev-pair-04",
        suggested_lexical_anchors=["MailBox-Pro", "SYNC_TIMEOUT_77", "OAuth", "清除本地缓存"],
    ),
    _case(
        "sd-pair-04-curated",
        "dev",
        "paired_curated",
        "MailBox-Pro 移动端企业邮箱出现 SYNC_TIMEOUT_77 无法同步邮件的原因和处理步骤是什么？",
        "通常因密码变更导致 OAuth 刷新令牌失效，需在客户端点击“清除本地缓存并重新登录 SSO”。",
        [("STRESS-DEV-MAIL-SYNC", "SYNC_TIMEOUT_77")],
        pair_id="dev-pair-04",
        suggested_lexical_anchors=["MailBox-Pro", "SYNC_TIMEOUT_77"],
    ),
    _case(
        "sd-pair-05-raw",
        "dev",
        "paired_raw_template",
        "申请人：周明\n部门：前端组\n---\n你好，麻烦问一下昨晚发版本加班到晚上十点多打车回家的车费能不能报销？要多久内提交？",
        "工作日 21:30 后因故障处理或发布加班可走企业用车，或凭电子发票与行程单在次月 5 个工作日内通过 Pulse-Fin 报销。",
        [("STRESS-DEV-TRAVEL-TAXI", "工作日 21:30 之后下班")],
        pair_id="dev-pair-05",
        suggested_lexical_anchors=["差旅费", "市内交通", "Pulse-Fin", "21:30"],
    ),
    _case(
        "sd-pair-05-curated",
        "dev",
        "paired_curated",
        "工作日加班打车报销的起始时间标准和 Pulse-Fin 提交期限是什么？",
        "21:30 后下班可报销，需在次月 5 个工作日内通过 Pulse-Fin 提交。",
        [("STRESS-DEV-TRAVEL-TAXI", "工作日 21:30 之后下班")],
        pair_id="dev-pair-05",
        suggested_lexical_anchors=["Pulse-Fin", "市内交通", "21:30"],
    ),
    _case(
        "sd-pair-06-raw",
        "dev",
        "paired_raw_template",
        "申请人：孙宇\n所属部门：招聘组\n- [ ] 已确认网络连接正常\n---\n请问一下明天有外部面试官来公司，怎么给对方开临时 WiFi？能用几个小时、连几台设备？",
        "在企业微信工作台“访客网络”小程序生成动态上网凭证连接 ChengWan-Guest，最长有效 12 小时，最多绑定 2 台终端。",
        [("STRESS-DEV-WIFI-GUEST", "ChengWan-Guest")],
        pair_id="dev-pair-06",
        suggested_lexical_anchors=["Guest-WiFi", "ChengWan-Guest", "访客网络"],
    ),
    _case(
        "sd-pair-06-curated",
        "dev",
        "paired_curated",
        "Guest-WiFi（ChengWan-Guest）访客凭证如何生成？有效期和终端数量上限是多少？",
        "通过企业微信“访客网络”小程序生成，最长有效 12 小时，限绑 2 台终端。",
        [("STRESS-DEV-WIFI-GUEST", "ChengWan-Guest")],
        pair_id="dev-pair-06",
        suggested_lexical_anchors=["Guest-WiFi", "ChengWan-Guest"],
    ),
    # 2. 低锚点口语/症状题（8 题：刻意不含正式文档名/错误码/系统英文名）
    _case(
        "sd-low-01",
        "dev",
        "low_anchor_colloquial",
        "出国出差前想在国外连上家里办公内网，要提前几天报备？路线应该怎么选才不掉线？",
        "须至少提前 2 个工作日提交跨境白名单登记并绑定硬件 TOTP，且手动将线路区域切换为 SG-Relay 或 EU-Relay 中继节点。",
        [
            ("STRESS-DEV-VPN-OVERSEAS", "提前 2 个工作日"),
            ("STRESS-DEV-VPN-OVERSEAS", "SG-Relay 或 EU-Relay"),
        ],
        suggested_lexical_anchors=["Orion-SSL-VPN", "跨境白名单", "SG-Relay", "EU-Relay"],
    ),
    _case(
        "sd-low-02",
        "dev",
        "low_anchor_colloquial",
        "动态验证码连着输错好几次登不进去了，要等多久自动恢复？急着进系统怎么办？",
        "连续输错 5 次自动锁定 30 分钟；紧急解锁可致电安全响应专线完成身份核验后重置。",
        [("STRESS-DEV-VPN-OVERSEAS", "连续输错动态口令 5 次")],
        suggested_lexical_anchors=["Orion-SSO", "动态口令", "双因素认证", "锁定"],
    ),
    _case(
        "sd-low-03",
        "dev",
        "low_anchor_colloquial",
        "刚入职的新同事去哪一层拿笔记本？开发岗位默认给多大内存的机器，屏幕有坏点几天内能直接换？",
        "前往 B 座 3 层 IT 资产发放窗口（IT-ASSET-02）领取；研发岗默认 32GB 内存；物理瑕疵 7 天内可零审批快速换机。",
        [
            ("STRESS-DEV-ONBOARD-LAPTOP", "IT-ASSET-02"),
            ("STRESS-DEV-ONBOARD-LAPTOP", "32GB 内存机型"),
        ],
        suggested_lexical_anchors=["办公设备领用", "IT-ASSET-02", "Asset-Portal", "32GB"],
    ),
    _case(
        "sd-low-04",
        "dev",
        "low_anchor_colloquial",
        "去机场打车花了两百多块能全报吗？另外领了每天出差交通补助还能再报打车票吗？",
        "往返机场或高铁站单程上限 180 元，超出需延误证明或深夜说明并经部门总监特批；领取包干补贴的日期不得重复报销同日网约车发票。",
        [
            ("STRESS-DEV-TRAVEL-TAXI", "单程上限为 180 元"),
            ("STRESS-DEV-TRAVEL-TAXI", "不得重复报销同日网约车发票"),
        ],
        suggested_lexical_anchors=["差旅费", "市内交通补贴", "包干补贴", "180"],
    ),
    _case(
        "sd-low-05",
        "dev",
        "low_anchor_colloquial",
        "工牌弄丢了刷不了门怎么办？补一张新卡要交多少钱、几天拿到？",
        "先在行政门户挂失冻结权限并到 A 座 1 层前台领临时卡；补办工本费 30 元，3 个工作日内完成。",
        [("STRESS-DEV-PRINT-BADGE", "补办新工牌工本费为 30 元")],
        suggested_lexical_anchors=["门禁卡", "挂失补办", "漫游打印", "30 元"],
    ),
    _case(
        "sd-low-06",
        "dev",
        "low_anchor_colloquial",
        "发给客户的资料包有八十兆邮件发不出去，应该怎么传给对方？",
        "邮件附件上限 50MB，超限资料改用企业云盘生成带 7 天有效期的加密外链发送。",
        [("STRESS-DEV-MAIL-SYNC", "附件单封邮件发送上限为 50MB")],
        suggested_lexical_anchors=["企业邮箱", "50MB", "加密外链", "企业云盘"],
    ),
    _case(
        "sd-low-07",
        "dev",
        "low_anchor_colloquial",
        "文件点打印之后忘了去机器旁边刷卡取，隔一天还能打出来吗？",
        "安全漫游打印队列仅暂存 24 小时，超时未刷卡释放将自动销毁。",
        [("STRESS-DEV-PRINT-BADGE", "仅在打印队列暂存 24 小时")],
        suggested_lexical_anchors=["漫游打印", "打印队列", "24 小时"],
    ),
    _case(
        "sd-low-08",
        "dev",
        "low_anchor_colloquial",
        "之前审批装过的工具下次重装还要重新找老板批吗？提权后管理员身份会一直留着吗？",
        "2 小时后本地管理员权限自动回收，已批准的二进制哈希写入白名单 180 天，无需重复审批。",
        [("STRESS-DEV-SOFTWARE-PERM", "写入白名单 180 天")],
        suggested_lexical_anchors=["Form-UAC-09", "临时本地提权", "白名单", "180 天"],
    ),
    # 3. 跨段共现与拒答题（4 题）
    _case(
        "sd-cross-01",
        "dev",
        "cross_chunk_section",
        "海外跨境接入同时涉及前置白名单天数和报错 ERR_619 时的证书刷新命令，分别是什么？",
        "须提前 2 个工作日提交跨境白名单登记；遇 ERR_619 执行 orion-cert-refresh --force 刷新证书并切 TCP-443。",
        [
            ("STRESS-DEV-VPN-OVERSEAS", "提前 2 个工作日"),
            ("STRESS-DEV-VPN-OVERSEAS", "orion-cert-refresh --force"),
        ],
        suggested_lexical_anchors=["Orion-SSL-VPN", "跨境白名单", "ERR_619", "orion-cert-refresh"],
    ),
    _case(
        "sd-cross-02",
        "dev",
        "cross_chunk_section",
        "线上查库必须经由什么入口、由谁双重审批，以及能否导出原始明细表？",
        "必须通过 Bastion-GW 堡垒机发起会话，由研发负责人与 DBA 值班组双重确认，禁止导出原始明细表。",
        [
            ("STRESS-DEV-BASTION-DB", "Bastion-GW"),
            ("STRESS-DEV-BASTION-DB", "禁止导出原始明细表"),
        ],
        suggested_lexical_anchors=["Bastion-GW", "只读副本", "DBA", "脱敏视图"],
    ),
    _case(
        "sd-refusal-01",
        "dev",
        "refusal",
        "公司食堂早餐的餐补金额是多少？",
        "未在知识库中找到公司食堂早餐餐补金额的相关规定。",
        [],
        expected_outcome="refusal",
    ),
    _case(
        "sd-refusal-02",
        "dev",
        "refusal",
        "员工购买股票期权的行权价格折扣比例是多少？",
        "未在知识库中找到股票期权行权价格折扣比例的相关信息。",
        [],
        expected_outcome="refusal",
    ),
    # ========== HOLDOUT CASES (20) ==========
    # 1. Raw vs Curated 配对题（4 对 = 8 题）
    _case(
        "sh-pair-01-raw",
        "holdout",
        "paired_raw_template",
        "<!-- security alert -->\n申请人：陈工\n部门：支付研发\n- [x] 已截图报错信息\n---\n你好，请问一下刚才不小心把数据库密码推到代码库里触发了 SEC_LEAK_901，我直接 git revert 一下行不行？",
        "仅执行 git revert 不视为完成清除；必须在 30 分钟内吊销并轮换已暴露凭据，并提交安全事件单由 SecOps 使用 git-filter-repo 彻底清理历史提交。",
        [("STRESS-HOLD-CODE-SECRET", "SEC_LEAK_901")],
        pair_id="hold-pair-01",
        suggested_lexical_anchors=["GitLab", "SEC_LEAK_901", "git-filter-repo", "SecOps"],
    ),
    _case(
        "sh-pair-01-curated",
        "holdout",
        "paired_curated",
        "GitLab 触发密钥泄漏告警 SEC_LEAK_901 后的处置时限和历史清理要求是什么？",
        "30 分钟内吊销轮换凭据，并由 SecOps 通过 git-filter-repo 彻底清理历史提交，不能只用 git revert。",
        [("STRESS-HOLD-CODE-SECRET", "SEC_LEAK_901")],
        pair_id="hold-pair-01",
        suggested_lexical_anchors=["GitLab", "SEC_LEAK_901", "git-filter-repo"],
    ),
    _case(
        "sh-pair-02-raw",
        "holdout",
        "paired_raw_template",
        "申请人：刘算法\n部门：大模型组\n提交时间：2026-09-15\n---\n麻烦帮我查下我开的训练容器提示 GPU_RECLAIM_72 被收走了，这是多少小时不用就会被回收？盘里的模型权重还能找回吗？",
        "连续 48 小时 GPU 利用率低于 5% 发预警，第 72 小时触发 GPU_RECLAIM_72 自动回收并释放本地临时盘数据，需提前将检查点存至对象存储。",
        [("STRESS-HOLD-CLOUD-GPU", "GPU_RECLAIM_72")],
        pair_id="hold-pair-02",
        suggested_lexical_anchors=["Compute-Hub", "GPU_RECLAIM_72", "对象存储", "闲置回收"],
    ),
    _case(
        "sh-pair-02-curated",
        "holdout",
        "paired_curated",
        "内部 AI 算力集群触发 GPU_RECLAIM_72 闲置回收的条件及本地临时盘数据影响是什么？",
        "连续 48 小时利用率低于 5% 预警、第 72 小时回收，本地临时盘数据一并释放。",
        [("STRESS-HOLD-CLOUD-GPU", "GPU_RECLAIM_72")],
        pair_id="hold-pair-02",
        suggested_lexical_anchors=["GPU_RECLAIM_72", "闲置回收", "Compute-Hub"],
    ),
    _case(
        "sh-pair-03-raw",
        "holdout",
        "paired_raw_template",
        "申请人：吴经理\n所属部门：运营部\n- [x] 已确认权限归属\n---\n请问一下团队有位同学明天离职，我需要看他之前跟进客户的往来邮件，要走什么单子？最多能看几天？",
        "须在离职前 3 个工作日发起《邮箱只读代管申请（Form-OFF-04）》，经法务合规复核后开通最长 90 天的只读归档视图。",
        [("STRESS-HOLD-OFFBOARD-HANDOVER", "Form-OFF-04")],
        pair_id="hold-pair-03",
        suggested_lexical_anchors=["Form-OFF-04", "邮箱只读代管", "90 天", "离职"],
    ),
    _case(
        "sh-pair-03-curated",
        "holdout",
        "paired_curated",
        "直属主管申请离职员工邮箱只读代管（Form-OFF-04）的提前时限、审批方和最长查阅周期是什么？",
        "离职前 3 个工作日发起，法务合规复核，最长开通 90 天只读归档视图。",
        [("STRESS-HOLD-OFFBOARD-HANDOVER", "Form-OFF-04")],
        pair_id="hold-pair-03",
        suggested_lexical_anchors=["Form-OFF-04", "只读归档", "法务合规"],
    ),
    _case(
        "sh-pair-04-raw",
        "holdout",
        "paired_raw_template",
        "申请人：周行政\n部门：市场部\n- [x] 已重启电脑\n---\n你好，会议室大屏无线投屏连不上报错 AV_PAIR_504，马上开会了怎么处理？",
        "确认笔记本已切换至办公内网而非访客网段，或改用桌面 Type-C 直连采集线投屏。",
        [("STRESS-HOLD-MEETING-AV", "AV_PAIR_504")],
        pair_id="hold-pair-04",
        suggested_lexical_anchors=["AV_PAIR_504", "无线投屏", "Type-C"],
    ),
    _case(
        "sh-pair-04-curated",
        "holdout",
        "paired_curated",
        "智能会议室无线投屏提示错误码 AV_PAIR_504 时如何排查或替代？",
        "确认笔记本连接办公内网而非访客网段，或改用桌面 Type-C 直连采集线。",
        [("STRESS-HOLD-MEETING-AV", "AV_PAIR_504")],
        pair_id="hold-pair-04",
        suggested_lexical_anchors=["AV_PAIR_504", "无线投屏"],
    ),
    # 2. 低锚点口语题（8 题）
    _case(
        "sh-low-01",
        "holdout",
        "low_anchor_colloquial",
        "感冒发烧想请两天假在家休息，要不要去医院开单子？不交证明会怎样？",
        "连续请病假达到或超过 2 个工作日，须在返岗后 5 个工作日内补传二级及以上公立医院诊断证明与收费票据，逾期自动转事假折算扣薪。",
        [("STRESS-HOLD-LEAVE-SICK", "连续请病假达到或超过 2 个工作日")],
        suggested_lexical_anchors=["带薪病假", "Pulse-HR", "诊断证明", "公立医院"],
    ),
    _case(
        "sh-low-02",
        "holdout",
        "low_anchor_colloquial",
        "一年里头全额发工资的病假有几天？只请一天需要传病历吗？",
        "正式员工每年享有 6 天全薪病假，单次不超过 1 天可在 Pulse-HR 免证明快速审批。",
        [("STRESS-HOLD-LEAVE-SICK", "享有 6 天全薪病假")],
        suggested_lexical_anchors=["全薪病假", "Pulse-HR", "免证明"],
    ),
    _case(
        "sh-low-03",
        "holdout",
        "low_anchor_colloquial",
        "项目要借八张高端显卡跑大模型，每周什么时候统一审批？",
        "申请超过 4 张 A100/H800 须在 Compute-Hub 提交，技术委员会每逢周二与周四下午集中评审。",
        [("STRESS-HOLD-CLOUD-GPU", "每逢周二与周四下午集中评审")],
        suggested_lexical_anchors=["Compute-Hub", "GPU 配额", "A100", "技术委员会"],
    ),
    _case(
        "sh-low-04",
        "holdout",
        "low_anchor_colloquial",
        "给外部合作方发云盘文档链接最多能设几天不过期？发客户名单还要找谁批？",
        "外部链接最长有效期 14 天且须开启仅预览禁下载与动态水印；涉及客户清单等 L3 机密级须额外经信息安全官审批并颁发一次性提取码。",
        [
            ("STRESS-HOLD-SHARED-DRIVE", "不得超过 14 天"),
            ("STRESS-HOLD-SHARED-DRIVE", "信息安全官审批"),
        ],
        suggested_lexical_anchors=["企业云盘", "L3 机密级", "动态水印", "信息安全官"],
    ),
    _case(
        "sh-low-05",
        "holdout",
        "low_anchor_colloquial",
        "离职那天下班前几点钟系统账号会自动停掉？",
        "离职员工所有 SSO、VPN 与代码库写权限在最后工作日 18:00 自动吊销。",
        [("STRESS-HOLD-OFFBOARD-HANDOVER", "最后工作日 18:00 自动吊销")],
        suggested_lexical_anchors=["离职", "SSO", "权限回收", "18:00"],
    ),
    _case(
        "sh-low-06",
        "holdout",
        "low_anchor_colloquial",
        "下周要办一场八十人的全员线上宣讲会，要不要提前找人现场保障网络和推流？",
        "超过 50 人的全员宣讲或外部发布会须提前 1 个工作日预约音视频保障支持，开启双链路备份推流。",
        [("STRESS-HOLD-MEETING-AV", "超过 50 人的全员宣讲")],
        suggested_lexical_anchors=["视频会议", "音视频保障", "双链路备份推流"],
    ),
    _case(
        "sh-low-07",
        "holdout",
        "low_anchor_colloquial",
        "把线上密钥不小心推到代码仓库后，代码合并请求会被平台怎么处理？",
        "扫描引擎触发 SEC_LEAK_901 并自动冻结该仓库合并请求。",
        [("STRESS-HOLD-CODE-SECRET", "自动冻结该仓库合并请求")],
        suggested_lexical_anchors=["GitLab", "SEC_LEAK_901", "合并请求"],
    ),
    _case(
        "sh-low-08",
        "holdout",
        "low_anchor_colloquial",
        "外部协作文档链接打开时能允许对方直接下载到本地吗？界面上会显示什么防泄密标记？",
        "必须启用“仅在线预览禁止下载”模式，并叠加访问者手机号动态水印。",
        [("STRESS-HOLD-SHARED-DRIVE", "访问者手机号动态水印")],
        suggested_lexical_anchors=["企业云盘", "动态水印", "禁止下载"],
    ),
    # 3. 跨段共现与拒答题（4 题）
    _case(
        "sh-cross-01",
        "holdout",
        "cross_chunk_section",
        "同时回答：单次请 1 天病假与连续请 3 天病假在医院证明要求上有何区别？",
        "单次不超 1 天可免证明快速审批；连续达到或超过 2 个工作日须在返岗后 5 个工作日内补传二级及以上公立医院诊断证明与收费票据。",
        [
            ("STRESS-HOLD-LEAVE-SICK", "单次请病假不超过 1 天"),
            ("STRESS-HOLD-LEAVE-SICK", "二级及以上公立医院"),
        ],
        suggested_lexical_anchors=["全薪病假", "Pulse-HR", "诊断证明"],
    ),
    _case(
        "sh-cross-02",
        "holdout",
        "cross_chunk_section",
        "同时回答：超 4 张训练卡何时评审，以及容器闲置多久触发 GPU_RECLAIM_72？",
        "超 4 张训练卡由技术委员会每周二、周四下午集中评审；连续 48 小时利用率低于 5% 预警、第 72 小时触发 GPU_RECLAIM_72 自动回收。",
        [
            ("STRESS-HOLD-CLOUD-GPU", "每逢周二与周四下午集中评审"),
            ("STRESS-HOLD-CLOUD-GPU", "GPU_RECLAIM_72"),
        ],
        suggested_lexical_anchors=["Compute-Hub", "GPU_RECLAIM_72", "技术委员会"],
    ),
    _case(
        "sh-refusal-01",
        "holdout",
        "refusal",
        "公司年终奖的发放月份和个税计税方式是什么？",
        "未在知识库中找到年终奖发放月份及个税计税方式的相关说明。",
        [],
        expected_outcome="refusal",
    ),
    _case(
        "sh-refusal-02",
        "holdout",
        "refusal",
        "园区地下车库月租停车位的收费标准是多少？",
        "未在知识库中找到地下车库月租停车位收费标准的相关信息。",
        [],
        expected_outcome="refusal",
    ),
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build() -> None:
    docs_dir = ROOT / "documents"
    docs_dir.mkdir(parents=True, exist_ok=True)
    manifest_docs: list[dict[str, Any]] = []
    for doc in DOCUMENTS:
        filename = f"{doc['document_id']}.md"
        path = docs_dir / filename
        raw = doc["content"].encode("utf-8")
        path.write_bytes(raw)
        manifest_docs.append(
            {
                "document_id": doc["document_id"],
                "path": f"documents/{filename}",
                "split": doc["split"],
                "topic": doc["topic"],
                "format": "md",
                "is_distractor": doc["is_distractor"],
                "title": doc["title"],
                "sha256": _sha256_bytes(raw),
            }
        )

    rag_bytes = (json.dumps(CASES, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (ROOT / "rag_cases.json").write_bytes(rag_bytes)

    agent_cases = [
        {
            "case_id": "stress-agent-01",
            "question": "海外出差连 VPN 报 ERR_619 怎么处理？",
            "expected_tool": "search_knowledge",
        }
    ]
    agent_bytes = (json.dumps(agent_cases, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (ROOT / "agent_cases.json").write_bytes(agent_bytes)

    manifest = {
        "schema_version": "1.0",
        "suite": "it-ops-lexical-stress",
        "version": "1.0.0",
        "layout": "multi_document",
        "synthetic": True,
        "snapshot_date": "2026-11-24",
        "business_date": "2026-11-24",
        "provenance": {
            "authorship": "针对 arXiv:2611.20455 检索差距复查（R-105）构造的全虚构中文企业 IT 压力测试套件。",
            "real_data_used": False,
            "external_model_calls_used_for_generation": False,
        },
        "split_policy": {
            "unit": "topic_and_documents",
            "dev": "检索底座对照与参数调试（含 6 对 Raw/Curated 双视图 + 8 低锚点口语 + 2 跨段 + 2 拒答）",
            "holdout": "冻结保留压力集（含 4 对 Raw/Curated 双视图 + 8 低锚点口语 + 2 跨段 + 2 拒答）",
        },
        "documents": manifest_docs,
        "rag_cases_path": "rag_cases.json",
        "rag_cases_sha256": _sha256_bytes(rag_bytes),
        "agent_cases_path": "agent_cases.json",
        "agent_cases_sha256": _sha256_bytes(agent_bytes),
    }
    (ROOT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    dev_count = sum(1 for item in CASES if item["split"] == "dev")
    holdout_count = sum(1 for item in CASES if item["split"] == "holdout")
    print(
        f"Generated it_ops_lexical_stress_v1: {len(manifest_docs)} docs, "
        f"{dev_count} dev cases, {holdout_count} holdout cases."
    )


if __name__ == "__main__":
    build()
