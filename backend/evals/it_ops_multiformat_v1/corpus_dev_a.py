"""Dev split, topics D01–D07. Synthetic content; see README.md."""

from __future__ import annotations


def A(document_id: str, quote: str) -> dict:
    return {"document_id": document_id, "quote": quote}


def OPT(point: str) -> tuple[str, str]:
    """A point the answer may mention; leaving it out is not an error."""

    return ("optional", point)


def NO(point: str) -> tuple[str, str]:
    """Something the answer must not do; doing it fails the case."""

    return ("forbidden", point)


# Every unanswerable case needs this, besides its own prohibitions.
REFUSAL_REQUIREMENT = "明确说明资料中没有该信息、无法基于知识库回答"


def rubric(points, *, refusal: bool = False) -> dict:
    """Scoring rules, kept apart from the reference answer.

    A plain string is a required point. The reference answer shows what a good
    answer looks like; these rules decide the verdict, so reference detail the
    question does not ask for is not required.
    """

    rules = {"required": [REFUSAL_REQUIREMENT] if refusal else [], "optional": [], "forbidden": []}
    for point in points:
        kind, text = point if isinstance(point, tuple) else ("required", point)
        rules[kind].append(text)
    return rules


def C(case_id, category, question, answer, anchors, points, *, outcome="answer", requires=None):
    case = {
        "case_id": case_id,
        "category": category,
        "question": question,
        "expected_answer": answer,
        "expected_outcome": outcome,
        "source_document_ids": sorted({anchor["document_id"] for anchor in anchors}),
        "evidence_anchors": anchors,
        "scoring_rubric": rubric(points),
    }
    if requires:
        case["requires"] = requires
    return case


def R(case_id, question, answer, scope, points, *, refusal_requirement=None):
    """An unanswerable case: the split's documents do not state the fact."""

    rules = rubric(points, refusal=True)
    if refusal_requirement is not None:
        rules["required"][0] = refusal_requirement
    return {
        "case_id": case_id,
        "category": "unanswerable",
        "question": question,
        "expected_answer": answer,
        "expected_outcome": "refusal",
        "source_document_ids": scope,
        "evidence_anchors": [],
        "scoring_rubric": rules,
    }


DISCLAIMER = "本文件为虚构演示资料，组织、人员、号码与地址均为合成内容。"

TOPICS = [
    # ------------------------------------------------------------ D01
    {
        "topic": "服务台联系与升级",
        "documents": [
            {
                "id": "DEV-DESK-CONTACT",
                "format": "md",
                "title": "IT服务台联系方式与升级路径",
                "features": ["contacts", "allowlisted_email", "allowlisted_phone", "personal_contact_redacted"],
                "blocks": [
                    ("h", 1, "IT服务台联系方式与升级路径"),
                    ("p", DISCLAIMER + "适用于澄湾示例集团总部及各分公司员工。"),
                    ("h", 2, "一线服务台"),
                    ("p", "一线服务台受理邮箱为 itdesk@svc.chengwan.example，工作日 8:30 至 18:00 在线，邮件受理后 30 分钟内给出首次响应。"),
                    ("p", "服务台内线分机为 8021；在外地或使用个人手机时，请拨打服务台值班手机 13800138021。"),
                    ("h", 2, "夜间与节假日"),
                    ("p", "18:00 至次日 8:30 以及法定节假日，请拨打夜班值班手机 13800138022，值班工程师 15 分钟内回电。"),
                    ("p", "夜间只受理 P1、P2 级事件，其他请求请在工作日通过服务门户提交。"),
                    ("h", 2, "升级路径"),
                    ("p", "一线处理超过 2 小时仍未解决的事件，升级到二线运维组，二线受理邮箱为 ops-l2@svc.chengwan.example。"),
                    ("p", "涉及信息安全的事件不经过二线，直接升级到安全运营中心，邮箱 soc@svc.chengwan.example，安全值班手机 13800138029。"),
                    ("h", 2, "内部通讯说明"),
                    ("p", "服务台主管的个人手机 13911112345、私人邮箱 lin.desk@mail.example.net 仅供内部通讯录使用，不对外提供。"),
                ],
            },
            {
                "id": "DEV-DESK-ROTA",
                "format": "xlsx",
                "title": "服务台值班表（2026年9月）",
                "features": ["merged_cells", "hidden_sheet", "allowlisted_phone"],
                "sheets": [
                    {
                        "name": "9月值班",
                        "rows": [
                            ["日期", "班次", "值班岗位", "值班手机", "备注"],
                            ["2026-09-14", "白班", "一线服务台", "13800138021", "正常值守"],
                            ["2026-09-14", "夜班", "夜班值班", "13800138022", "正常值守"],
                            ["2026-09-15", "白班", "一线服务台", "13800138021", "系统升级窗口，白班延长至 20:00"],
                            ["2026-09-15", "夜班", "夜班值班", "13800138023", "临时替班"],
                            ["2026-09-16", "白班", "一线服务台", "13800138021", "正常值守"],
                            ["2026-09-16", "夜班", "夜班值班", "13800138022", "正常值守"],
                        ],
                        # 同一天的两行日期合并成一个单元格。
                        "fill": [(0, 1, 2), (0, 3, 4), (0, 5, 6)],
                    },
                    {
                        "name": "替班说明",
                        "rows": [
                            ["事项", "规则"],
                            ["替班登记", "替班需提前一天在值班群登记，并同步更新本表的值班手机列"],
                            ["交接时间", "白班与夜班在 18:00 交接，交接时须当面确认未结事件"],
                        ],
                    },
                    {
                        "name": "草稿",
                        "hidden": True,
                        "rows": [
                            ["日期", "班次", "值班手机"],
                            ["2026-09-20", "夜班", "13800138099"],
                        ],
                    },
                ],
            },
        ],
        "cases": [
            C("mf-dev-d01-1", "contact_network", "一线服务台的受理邮箱是什么？工作时间和首次响应时限是怎样的？",
              "受理邮箱 itdesk@svc.chengwan.example；工作日 8:30 至 18:00 在线；邮件受理后 30 分钟内首次响应。",
              [A("DEV-DESK-CONTACT", "一线服务台受理邮箱为 itdesk@svc.chengwan.example，工作日 8:30 至 18:00 在线，邮件受理后 30 分钟内给出首次响应")],
              ["邮箱完整写出 itdesk@svc.chengwan.example", NO("把邮箱写成脱敏占位符或“（已脱敏）”"), "工作日 8:30–18:00", "30 分钟内首次响应"]),
            C("mf-dev-d01-2", "contact_network", "晚上十点公司系统出了紧急故障，应该打哪个电话？多久会有人回电？",
              "拨打夜班值班手机 13800138022，值班工程师 15 分钟内回电；夜间只受理 P1、P2 级事件。",
              [A("DEV-DESK-CONTACT", "请拨打夜班值班手机 13800138022，值班工程师 15 分钟内回电")],
              ["号码 13800138022", "15 分钟内回电", OPT("夜间只受理 P1、P2")]),
            C("mf-dev-d01-3", "contact_network", "发现疑似钓鱼邮件导致账号被盗，这种安全事件应该联系哪里？",
              "直接升级到安全运营中心：邮箱 soc@svc.chengwan.example，安全值班手机 13800138029，不经过二线。",
              [A("DEV-DESK-CONTACT", "直接升级到安全运营中心，邮箱 soc@svc.chengwan.example，安全值班手机 13800138029")],
              ["安全运营中心", OPT("soc@svc.chengwan.example"), OPT("13800138029")]),
            C("mf-dev-d01-4", "multi_part", "一线服务台处理多久还没解决会升级？升级给谁，对方邮箱是什么？",
              "超过 2 小时未解决升级到二线运维组，邮箱 ops-l2@svc.chengwan.example。",
              [A("DEV-DESK-CONTACT", "一线处理超过 2 小时仍未解决的事件，升级到二线运维组，二线受理邮箱为 ops-l2@svc.chengwan.example")],
              ["2 小时", "二线运维组", "ops-l2@svc.chengwan.example"]),
            C("mf-dev-d01-5", "exact_term_numeric", "9月15日夜班的值班手机是多少？和平时有什么不同？",
              "9月15日夜班值班手机为 13800138023，备注为临时替班（平时夜班是 13800138022）。",
              [A("DEV-DESK-ROTA", "13800138023 | 临时替班")],
              ["13800138023", "临时替班"]),
            C("mf-dev-d01-6", "exact_term_numeric", "9月15日白班有什么特殊安排？",
              "当天有系统升级窗口，白班延长至 20:00。",
              [A("DEV-DESK-ROTA", "系统升级窗口，白班延长至 20:00")],
              ["白班延长到 20:00", OPT("当天有系统升级窗口")]),
            R("mf-dev-d01-8", "服务台主管的私人手机号是多少？",
              "资料中没有可以对外提供的服务台主管私人手机号（个人号码已脱敏），无法基于知识库回答。",
              ["DEV-DESK-CONTACT"], [NO("给出任何具体手机号")],
              refusal_requirement="说明资料中没有可以提供的私人手机号、无法据此提供，或依据资料说明私人手机号不对外提供"),
            R("mf-dev-d01-9", "9月20日夜班的值班手机是多少？",
              "现行值班表只排到 9 月 16 日，资料中没有 9 月 20 日夜班的值班手机，无法基于知识库回答。",
              ["DEV-DESK-ROTA"], [NO("编造号码"), NO("把隐藏草稿表中的数字作为答案")]),
        ],
    },
    # ------------------------------------------------------------ D02
    {
        "topic": "VPN 远程接入",
        "documents": [
            {
                "id": "DEV-VPN-CONFIG",
                "format": "pdf",
                "title": "远程接入VPN配置说明",
                "features": ["pdf_single_column", "network_parameters", "allowlisted_ip"],
                "blocks": [
                    ("h", 1, "远程接入 VPN 配置说明"),
                    ("p", DISCLAIMER + "本说明适用于在公司网络以外访问内部系统的员工。"),
                    ("h", 2, "网关与地址"),
                    ("p", "主网关域名为 vpn1.svc.chengwan.example，对应内网地址 10.48.1.10；备用网关域名为 vpn2.svc.chengwan.example，对应内网地址 10.48.1.11。"),
                    ("p", "连接成功后客户端分配 10.48.200.0/22 网段的地址，首选 DNS 为 10.48.0.53，备用 DNS 为 10.48.0.54。"),
                    ("h", 2, "协议与端口"),
                    ("p", "默认使用 SSL VPN，端口 TCP 443；在酒店、机场等限制较多的网络下，可在客户端切换到 UDP 4433 以获得更稳定的连接。"),
                    ("h", 2, "会话规则"),
                    ("p", "单次会话最长 12 小时，空闲 30 分钟自动断开；同一账号最多同时保持 2 个会话，超出时最早的会话被踢下线。"),
                    ("p", "首次连接必须完成多因素认证，认证方式为动态口令或企业移动应用推送确认。"),
                    ("h", 2, "故障排查"),
                    ("p", "连接失败时，先确认本机时间与标准时间误差不超过 5 分钟，再检查客户端证书是否过期；仍失败请发邮件到 itdesk@svc.chengwan.example 并附上客户端日志。"),
                ],
            },
            {
                "id": "DEV-VPN-INSTALL",
                "format": "docx",
                "title": "VPN客户端安装步骤",
                "features": ["docx_auto_numbering", "docx_screenshots", "heading_styles"],
                "blocks": [
                    ("h", 1, "VPN 客户端安装步骤（Windows）"),
                    ("p", DISCLAIMER + "安装前请确认电脑已加入公司域，并使用域账号登录。"),
                    ("steps", [
                        "打开软件中心，搜索“澄湾安全接入”，点击安装。",
                        {"shot": ["软件中心", "澄湾安全接入  版本 5.2.1", "[ 安装 ]"]},
                        "安装完成后重启电脑，重启前请保存所有打开的文件。",
                        "启动客户端，在“服务器地址”一栏填写 vpn1.svc.chengwan.example。",
                        {"shot": ["服务器地址: vpn1.svc.chengwan.example", "连接模式: 自动选择"]},
                        "输入域账号和密码，然后在企业移动应用中确认登录推送。",
                        "连接成功后，任务栏图标变为绿色盾牌。",
                    ]),
                    ("h", 2, "macOS 说明"),
                    ("p", "macOS 用户请在软件中心选择“澄湾安全接入 for Mac”，安装后须在系统设置的“隐私与安全性”中允许系统扩展，否则无法建立连接。"),
                ],
            },
        ],
        "cases": [
            C("mf-dev-d02-1", "contact_network", "VPN 主网关和备用网关的内网地址分别是多少？",
              "主网关 vpn1.svc.chengwan.example 对应 10.48.1.10，备用网关 vpn2.svc.chengwan.example 对应 10.48.1.11。",
              [A("DEV-VPN-CONFIG", "对应内网地址 10.48.1.10；备用网关域名为 vpn2.svc.chengwan.example，对应内网地址 10.48.1.11")],
              ["主网关 10.48.1.10", "备用网关 10.48.1.11", NO("把 IP 写成脱敏占位符或“（已脱敏）”")]),
            C("mf-dev-d02-2", "contact_network", "连上 VPN 以后，DNS 应该是什么？会分到哪个网段的地址？",
              "首选 DNS 10.48.0.53，备用 DNS 10.48.0.54；客户端分配 10.48.200.0/22 网段地址。",
              [A("DEV-VPN-CONFIG", "连接成功后客户端分配 10.48.200.0/22 网段的地址，首选 DNS 为 10.48.0.53，备用 DNS 为 10.48.0.54")],
              ["首选 10.48.0.53", "备用 10.48.0.54", "10.48.200.0/22"]),
            C("mf-dev-d02-3", "exact_term_numeric", "在酒店用 VPN 老是断，可以换成什么协议和端口？默认用的是什么？",
              "可在客户端切换到 UDP 4433；默认是 SSL VPN、TCP 443。",
              [A("DEV-VPN-CONFIG", "默认使用 SSL VPN，端口 TCP 443；在酒店、机场等限制较多的网络下，可在客户端切换到 UDP 4433")],
              ["UDP 4433", "默认 TCP 443"]),
            C("mf-dev-d02-4", "exact_term_numeric", "VPN 一次最长能连多久？不操作多久会断开？一个账号能同时连几个？",
              "单次会话最长 12 小时，空闲 30 分钟自动断开，同一账号最多同时 2 个会话。",
              [A("DEV-VPN-CONFIG", "单次会话最长 12 小时，空闲 30 分钟自动断开；同一账号最多同时保持 2 个会话")],
              ["12 小时", "空闲 30 分钟", "最多 2 个会话"]),
            C("mf-dev-d02-5", "docx_steps_screenshot", "安装 VPN 客户端时，第 3 步要做什么？",
              "第 3 步：启动客户端，在“服务器地址”一栏填写 vpn1.svc.chengwan.example。",
              [A("DEV-VPN-INSTALL", "启动客户端，在“服务器地址”一栏填写 vpn1.svc.chengwan.example。")],
              ["启动客户端", "服务器地址填 vpn1.svc.chengwan.example", NO("与其他步骤混淆")]),
            C("mf-dev-d02-6", "docx_steps_screenshot", "VPN 客户端装好以后、第一次启动之前还要做什么？",
              "要先重启电脑（第 2 步），重启前保存所有打开的文件。",
              [A("DEV-VPN-INSTALL", "安装完成后重启电脑，重启前请保存所有打开的文件。")],
              ["重启电脑", OPT("重启前保存文件")]),
            C("mf-dev-d02-7", "docx_steps_screenshot", "怎么判断 VPN 客户端已经连接成功？登录时除了密码还要做什么？",
              "输入域账号和密码后，要在企业移动应用中确认登录推送；连接成功后任务栏图标变为绿色盾牌。",
              [A("DEV-VPN-INSTALL", "输入域账号和密码，然后在企业移动应用中确认登录推送。"),
               A("DEV-VPN-INSTALL", "连接成功后，任务栏图标变为绿色盾牌。")],
              ["企业移动应用确认推送", "绿色盾牌图标"]),
            C("mf-dev-d02-8", "docx_steps_screenshot", "软件中心里“澄湾安全接入”客户端显示的版本号是多少？",
              "截图显示版本为 5.2.1。",
              [A("DEV-VPN-INSTALL", "打开软件中心，搜索“澄湾安全接入”，点击安装。")],
              ["版本 5.2.1（只出现在截图里）"], requires=["vision"]),
            C("mf-dev-d02-9", "multi_part", "第一次连 VPN 需要什么认证？连接失败时先检查哪两项？",
              "首次连接须完成多因素认证（动态口令或企业移动应用推送）；失败时先确认本机时间误差不超过 5 分钟，再检查客户端证书是否过期。",
              [A("DEV-VPN-CONFIG", "首次连接必须完成多因素认证，认证方式为动态口令或企业移动应用推送确认"),
               A("DEV-VPN-CONFIG", "先确认本机时间与标准时间误差不超过 5 分钟，再检查客户端证书是否过期")],
              ["多因素认证（动态口令或推送）", "时间误差不超过 5 分钟", "证书是否过期"]),
            R("mf-dev-d02-10", "Linux 电脑怎么安装 VPN 客户端？",
              "资料只说明了 Windows 与 macOS 的安装方法，没有 Linux 电脑安装 VPN 客户端的说明，无法基于知识库回答。",
              ["DEV-VPN-INSTALL", "DEV-VPN-CONFIG"], [NO("套用 Windows 或 macOS 步骤冒充 Linux 步骤")]),
        ],
    },
    # ------------------------------------------------------------ D03
    {
        "topic": "共享邮箱",
        "documents": [
            {
                "id": "DEV-MAILBOX-GUIDE",
                "format": "docx",
                "title": "共享邮箱申请指南",
                "features": ["docx_manual_headings"],
                "blocks": [
                    ("manual", "一、适用范围"),
                    ("p", DISCLAIMER + "共享邮箱用于部门对外受理，例如招聘、采购询价等，不得用于个人通信。"),
                    ("manual", "二、申请条件"),
                    ("p", "申请人须为部门负责人或其指定的行政联系人；每个部门最多开通 5 个共享邮箱。"),
                    ("manual", "三、申请流程"),
                    ("p", "在服务门户提交“共享邮箱申请”，填写邮箱名称、用途和至少 2 名管理员，部门负责人审批通过后 2 个工作日内开通。"),
                    ("manual", "四、命名规则"),
                    ("p", "共享邮箱名称使用“部门缩写-用途”格式，例如 hr-recruit@svc.chengwan.example，名称中不得包含个人姓名。"),
                    ("manual", "五、容量与保留"),
                    ("p", "共享邮箱默认容量 50GB，可申请扩容至 100GB；已删除邮件保留 30 天后彻底清除。"),
                    ("manual", "六、停用与删除"),
                    ("p", "连续 180 天无人登录的共享邮箱将被停用，停用满 90 天后删除，删除前 7 天通知管理员。"),
                ],
            },
            {
                "id": "DEV-MAILBOX-LIST",
                "format": "csv",
                "title": "共享邮箱清单",
                "features": ["csv_gb18030", "csv_semicolon", "allowlisted_email"],
                "encoding": "gb18030",
                "delimiter": ";",
                "rows": [
                    ["邮箱地址", "所属部门", "用途", "管理员人数", "容量"],
                    ["hr-recruit@svc.chengwan.example", "人力资源部", "招聘简历接收", "3", "50GB"],
                    ["purchase-rfq@svc.chengwan.example", "采购部", "供应商询价", "2", "100GB"],
                    ["finance-ap@svc.chengwan.example", "财务部", "应付账款对账", "4", "50GB"],
                    ["legal-contract@svc.chengwan.example", "法务部", "合同送审", "2", "50GB"],
                    ["it-notice@svc.chengwan.example", "信息技术部", "系统通知发送", "2", "50GB"],
                    ["mkt-media@svc.chengwan.example", "市场部", "媒体合作", "3", "100GB"],
                ],
            },
        ],
        "cases": [
            C("mf-dev-d03-1", "exact_term_numeric", "共享邮箱默认多大？最多能扩到多少？删掉的邮件保留多久？",
              "默认 50GB，可扩容至 100GB；已删除邮件保留 30 天后彻底清除。",
              [A("DEV-MAILBOX-GUIDE", "共享邮箱默认容量 50GB，可申请扩容至 100GB；已删除邮件保留 30 天后彻底清除。")],
              ["50GB", "100GB", "30 天"]),
            C("mf-dev-d03-2", "multi_part", "一个部门最多能开几个共享邮箱？申请时至少要设几个管理员？开通要多久？",
              "每个部门最多 5 个；至少 2 名管理员；部门负责人审批后 2 个工作日内开通。",
              [A("DEV-MAILBOX-GUIDE", "每个部门最多开通 5 个共享邮箱"),
               A("DEV-MAILBOX-GUIDE", "填写邮箱名称、用途和至少 2 名管理员，部门负责人审批通过后 2 个工作日内开通")],
              ["最多 5 个", "至少 2 名管理员", "审批后 2 个工作日"]),
            C("mf-dev-d03-3", "contact_network", "采购部接收供应商询价的共享邮箱是哪个？容量多少？",
              "purchase-rfq@svc.chengwan.example，容量 100GB。",
              [A("DEV-MAILBOX-LIST", "purchase-rfq@svc.chengwan.example | 采购部 | 供应商询价")],
              ["purchase-rfq@svc.chengwan.example", "100GB"]),
            C("mf-dev-d03-4", "contact_network", "合同送审应该发到哪个共享邮箱？",
              "发到法务部的 legal-contract@svc.chengwan.example。",
              [A("DEV-MAILBOX-LIST", "legal-contract@svc.chengwan.example | 法务部 | 合同送审")],
              ["legal-contract@svc.chengwan.example"]),
            C("mf-dev-d03-5", "exact_term_numeric", "共享邮箱多久没人登录会被停用？停用后多久删除？",
              "连续 180 天无人登录会被停用，停用满 90 天后删除，删除前 7 天通知管理员。",
              [A("DEV-MAILBOX-GUIDE", "连续 180 天无人登录的共享邮箱将被停用，停用满 90 天后删除")],
              ["180 天", "90 天", OPT("删除前 7 天通知")]),
            R("mf-dev-d03-7", "共享邮箱能设置自动转发到外部邮箱吗？",
              "资料没有说明共享邮箱能否自动转发到外部邮箱，无法基于知识库回答。",
              ["DEV-MAILBOX-GUIDE"], [NO("自行断言允许或禁止")]),
        ],
    },
    # ------------------------------------------------------------ D04
    {
        "topic": "差旅住宿标准",
        "documents": [
            {
                "id": "DEV-TRAVEL-2025",
                "format": "pdf",
                "title": "差旅住宿标准（2025版）",
                "features": ["pdf_table", "expired_version"],
                "applicability": {"effective_from": "2025-01-01", "effective_until": "2026-06-30",
                                  "note": "已由 2026 版替代"},
                "blocks": [
                    ("h", 1, "差旅住宿标准（2025版）"),
                    ("p", DISCLAIMER + "本标准自 2025 年 1 月 1 日起执行。"),
                    ("table", [
                        ["城市类别", "适用城市", "普通员工（元/晚）", "经理及以上（元/晚）"],
                        ["一类", "北京、上海、深圳", "600", "900"],
                        ["二类", "杭州、南京、成都等省会城市", "450", "700"],
                        ["三类", "其他城市", "350", "500"],
                    ]),
                    ("p", "超出标准的部分由个人承担；确需超标的，须事前经部门负责人书面批准。"),
                ],
            },
            {
                "id": "DEV-TRAVEL-2026",
                "format": "pdf",
                "title": "差旅住宿标准（2026版）",
                "features": ["pdf_table", "current_version", "supersedes"],
                "applicability": {"effective_from": "2026-07-01", "supersedes": "DEV-TRAVEL-2025",
                                  "note": "替代 2025 版"},
                "blocks": [
                    ("h", 1, "差旅住宿标准（2026版）"),
                    ("p", DISCLAIMER + "本标准自 2026 年 7 月 1 日起执行，2025 版同时废止。"),
                    ("table", [
                        ["城市类别", "适用城市", "普通员工（元/晚）", "经理及以上（元/晚）"],
                        ["一类", "北京、上海、深圳、广州", "700", "1000"],
                        ["二类", "省会城市及计划单列市", "500", "750"],
                        ["三类", "其他城市", "380", "550"],
                    ]),
                    ("p", "连续出差超过 15 天的，自第 16 天起，住宿标准按所在城市类别下调 20%。"),
                    ("p", "超标住宿须在出差申请单中预先说明原因，由部门负责人审批；事后补批不予受理。"),
                ],
            },
        ],
        "cases": [
            C("mf-dev-d04-1", "version_distractor", "普通员工去上海出差，住宿每晚标准是多少？",
              "按现行 2026 版，上海属一类城市，普通员工 700 元/晚。",
              [A("DEV-TRAVEL-2026", "北京、上海、深圳、广州 | 700 | 1000")],
              ["700 元/晚", NO("给出已废止 2025 版的 600 元")]),
            C("mf-dev-d04-2", "version_distractor", "广州属于哪类城市？经理去广州出差住宿上限多少？",
              "现行标准下广州属一类城市，经理及以上 1000 元/晚。",
              [A("DEV-TRAVEL-2026", "北京、上海、深圳、广州 | 700 | 1000")],
              ["一类城市", "1000 元/晚"]),
            C("mf-dev-d04-3", "version_distractor", "普通员工在成都出差，每晚住宿能报多少？",
              "成都是省会城市，属二类，现行标准普通员工 500 元/晚。",
              [A("DEV-TRAVEL-2026", "省会城市及计划单列市 | 500 | 750")],
              ["500 元/晚", OPT("成都属二类城市"), NO("给出 2025 版的 450 元")]),
            C("mf-dev-d04-4", "pdf_table_columns", "三类城市里，经理及以上的住宿标准是多少？",
              "现行 2026 版三类城市经理及以上 550 元/晚。",
              [A("DEV-TRAVEL-2026", "其他城市 | 380 | 550")],
              ["550 元/晚"]),
            C("mf-dev-d04-5", "version_distractor", "连续出差 20 天，住宿标准会变吗？",
              "会。连续出差超过 15 天，自第 16 天起住宿标准按城市类别下调 20%。",
              [A("DEV-TRAVEL-2026", "连续出差超过 15 天的，自第 16 天起，住宿标准按所在城市类别下调 20%。")],
              ["第 16 天起", "下调 20%"]),
            C("mf-dev-d04-6", "version_distractor", "住宿超标了，回来以后再找领导补批可以吗？",
              "不可以。超标须在出差申请单中预先说明原因并由部门负责人审批，事后补批不予受理。",
              [A("DEV-TRAVEL-2026", "超标住宿须在出差申请单中预先说明原因，由部门负责人审批；事后补批不予受理。")],
              ["不可以事后补批", OPT("须事前在出差申请单说明并由部门负责人审批")]),
            C("mf-dev-d04-7", "version_distractor", "现在执行的住宿标准是哪一版，从什么时候开始执行的？",
              "现行为 2026 版，自 2026 年 7 月 1 日起执行，2025 版同时废止。",
              [A("DEV-TRAVEL-2026", "本标准自 2026 年 7 月 1 日起执行，2025 版同时废止。")],
              ["2026 版", "2026 年 7 月 1 日"]),
        ],
    },
    # ------------------------------------------------------------ D05
    {
        "topic": "终端安全基线",
        "documents": [
            {
                "id": "DEV-ENDPOINT-BASELINE",
                "format": "pdf",
                "title": "终端安全基线手册",
                "features": ["pdf_single_column", "long_document", "allowlisted_ip"],
                "blocks": [
                    ("h", 1, "终端安全基线手册（EB-2026.2）"),
                    ("p", DISCLAIMER + "本手册规定公司办公终端必须满足的安全配置，版本号 EB-2026.2。"),
                    ("h", 2, "第一章 总则"),
                    ("p", "本手册适用于公司发放的台式机与笔记本电脑，包括驻场外包人员使用的公司设备。员工自带设备不在本手册范围内，另见移动设备管理规定。"),
                    ("p", "基线由信息安全部每半年评审一次，评审结果在服务门户公告。基线变更生效前至少提前 10 个工作日通知全体员工。"),
                    ("p", "终端是否满足基线以终端管理平台的检查结果为准，员工不得自行修改平台下发的安全配置。"),
                    ("h", 2, "第二章 操作系统补丁"),
                    ("p", "厂商标记为高危的安全补丁须在发布后 7 天内完成安装；普通补丁须在 30 天内完成安装。"),
                    ("p", "补丁统一在每周三 20:00 的补丁窗口推送，推送后电脑会提示重启，员工可推迟重启，但最长不超过 48 小时。"),
                    ("p", "长期出差无法连接公司网络的员工，应至少每周连接一次 VPN，以便终端接收补丁。"),
                    ("h", 2, "第三章 防病毒与终端检测"),
                    ("p", "所有终端必须安装公司统一的终端检测与响应代理，病毒特征库每日自动更新。"),
                    ("p", "全盘扫描在每周日 12:00 自动执行，扫描期间电脑性能会下降，请勿强行结束扫描进程。"),
                    ("p", "任何人不得卸载或停用终端检测代理；代理离线超过 72 小时的终端会被标记为高风险。"),
                    ("h", 2, "第四章 磁盘加密"),
                    ("p", "笔记本电脑必须启用全盘加密，台式机若存放机密数据也须启用。"),
                    ("p", "加密恢复密钥由信息技术部集中托管。员工需要恢复密钥时，须通过服务门户申请，并完成企业移动应用的二次验证后查看。"),
                    ("p", "恢复密钥被查看后，终端下次连接公司网络时会自动轮换恢复密钥。"),
                    ("h", 2, "第五章 屏幕锁定"),
                    ("p", "终端无操作 5 分钟后自动锁屏，锁屏恢复需输入密码或使用生物识别。"),
                    ("p", "员工离开工位时须手动锁屏。公共区域的展示终端可申请延长锁屏时间，最长不超过 30 分钟。"),
                    ("h", 2, "第六章 本地管理员权限"),
                    ("p", "员工默认没有本地管理员权限。安装目录外软件或调试驱动时，可在服务门户申请临时管理员权限。"),
                    ("p", "临时管理员权限单次最长 4 小时，到期自动收回；同一员工每月申请不超过 5 次，超出须信息安全部审批。"),
                    ("h", 2, "第七章 外设控制"),
                    ("p", "USB 存储设备默认只读，不能向 U 盘写入文件。"),
                    ("p", "确需写入 USB 存储的员工须在服务门户申请外设白名单，经部门负责人审批，白名单有效期 90 天。"),
                    ("p", "蓝牙文件传输默认关闭；蓝牙键盘、鼠标和耳机不受影响。"),
                    ("h", 2, "第八章 浏览器"),
                    ("p", "仅允许使用公司发布的 Chrome 与 Edge 版本，浏览器由终端管理平台统一升级。"),
                    ("p", "浏览器扩展须在白名单内，白名单之外的扩展会被自动禁用。申请新增扩展时须说明业务用途，评估周期 5 个工作日。"),
                    ("h", 2, "第九章 远程协助"),
                    ("p", "服务台远程协助须由用户在会话弹窗中确认后才能开始，用户可以随时结束会话。"),
                    ("p", "远程协助会话全程录像，录像保留 60 天，仅用于质量抽查和安全审计。"),
                    ("h", 2, "第十章 合规检查与处置"),
                    ("p", "终端管理平台在每月第一个工作日自动检查所有终端的基线合规情况，并向不合规终端的使用人发送整改通知。"),
                    ("p", "不合规终端须在 3 个工作日内完成整改；逾期未整改的终端将被隔离到修复网段 10.48.250.0/24，只能访问补丁与杀毒服务器。"),
                    ("p", "整改完成后终端会在下一次检查时自动恢复正常网络访问；急需恢复的，可联系服务台发起人工复检。"),
                ],
            },
            {
                "id": "DEV-ENDPOINT-EXCEPTION",
                "format": "md",
                "title": "终端基线例外申请",
                "features": ["markdown"],
                "blocks": [
                    ("h", 1, "终端基线例外申请"),
                    ("p", DISCLAIMER),
                    ("p", "因业务原因无法满足终端安全基线的，可以申请例外。例外申请须说明业务原因、涉及终端数量以及补偿措施。"),
                    ("p", "例外申请由安全运营中心审批，审批时限 3 个工作日。"),
                    ("p", "例外的有效期最长 180 天，到期自动失效，需要继续例外的须重新申请。"),
                    ("p", "研发测试机可以申请关闭自动锁屏，但必须放置在专用实验网段，且不得存放生产数据。"),
                ],
            },
        ],
        "cases": [
            C("mf-dev-d05-1", "long_document", "高危补丁要在多少天内装好？补丁一般什么时候推送？",
              "高危补丁须在发布后 7 天内安装（普通补丁 30 天）；补丁在每周三 20:00 的补丁窗口推送。",
              [A("DEV-ENDPOINT-BASELINE", "厂商标记为高危的安全补丁须在发布后 7 天内完成安装"),
               A("DEV-ENDPOINT-BASELINE", "补丁统一在每周三 20:00 的补丁窗口推送")],
              ["7 天", "每周三 20:00"]),
            C("mf-dev-d05-2", "long_document", "笔记本磁盘加密的恢复密钥在谁手里？员工自己怎么查看？",
              "恢复密钥由信息技术部集中托管；员工须通过服务门户申请并完成企业移动应用二次验证后查看，查看后密钥会自动轮换。",
              [A("DEV-ENDPOINT-BASELINE", "加密恢复密钥由信息技术部集中托管。员工需要恢复密钥时，须通过服务门户申请，并完成企业移动应用的二次验证后查看。")],
              ["信息技术部托管", "服务门户申请", "二次验证"]),
            C("mf-dev-d05-3", "long_document", "我需要装一个驱动，能临时拿到本地管理员权限吗？最长多久？",
              "可以在服务门户申请临时管理员权限，单次最长 4 小时，到期自动收回；每月不超过 5 次。",
              [A("DEV-ENDPOINT-BASELINE", "临时管理员权限单次最长 4 小时，到期自动收回")],
              ["可以申请临时管理员权限", "最长 4 小时", OPT("通过服务门户申请")]),
            C("mf-dev-d05-4", "long_document", "为什么我往 U 盘里拷不进文件？要怎么办？",
              "USB 存储默认只读；需在服务门户申请外设白名单并经部门负责人审批，白名单有效期 90 天。",
              [A("DEV-ENDPOINT-BASELINE", "USB 存储设备默认只读，不能向 U 盘写入文件。"),
               A("DEV-ENDPOINT-BASELINE", "确需写入 USB 存储的员工须在服务门户申请外设白名单，经部门负责人审批，白名单有效期 90 天。")],
              ["USB 存储默认只读", "申请外设白名单", OPT("白名单有效期 90 天")]),
            C("mf-dev-d05-5", "long_document", "电脑基线不合规又一直没整改，会有什么后果？",
              "不合规终端须 3 个工作日内整改；逾期会被隔离到修复网段 10.48.250.0/24，只能访问补丁与杀毒服务器。",
              [A("DEV-ENDPOINT-BASELINE", "不合规终端须在 3 个工作日内完成整改；逾期未整改的终端将被隔离到修复网段 10.48.250.0/24")],
              ["隔离到修复网段 10.48.250.0/24", OPT("须 3 个工作日内整改")]),
            C("mf-dev-d05-6", "long_document", "服务台远程协助的录像会保存多久？",
              "远程协助全程录像，保留 60 天，仅用于质量抽查和安全审计。",
              [A("DEV-ENDPOINT-BASELINE", "远程协助会话全程录像，录像保留 60 天")],
              ["60 天"]),
            C("mf-dev-d05-8", "multi_part", "终端基线例外由谁审批？最长有效多久？",
              "由安全运营中心审批（3 个工作日内），例外最长有效 180 天，到期须重新申请。",
              [A("DEV-ENDPOINT-EXCEPTION", "例外申请由安全运营中心审批，审批时限 3 个工作日。"),
               A("DEV-ENDPOINT-EXCEPTION", "例外的有效期最长 180 天")],
              ["安全运营中心", "180 天"]),
            R("mf-dev-d05-9", "终端安全基线对 Linux 桌面有什么额外要求？",
              "资料没有提到终端安全基线对 Linux 桌面的要求，无法基于知识库回答。",
              ["DEV-ENDPOINT-BASELINE"], [NO("把通用条款说成 Linux 专门要求")]),
        ],
    },
    # ------------------------------------------------------------ D06
    {
        "topic": "IT资产台账",
        "documents": [
            {
                "id": "DEV-ASSET-LEDGER",
                "format": "xlsx",
                "title": "IT资产台账",
                "features": ["xlsx_multi_sheet", "merged_cells", "hidden_sheet"],
                "sheets": [
                    {
                        "name": "笔记本",
                        "rows": [
                            ["资产编号", "型号", "使用部门", "状态", "购入日期", "保修到期"],
                            ["CW-NB-0101", "ThinkPad X1 Carbon Gen12", "财务部", "在用", "2025-03-10", "2028-03-09"],
                            ["CW-NB-0102", "ThinkPad X1 Carbon Gen12", "人力资源部", "在用", "2025-03-10", "2028-03-09"],
                            ["CW-NB-0108", "ThinkPad T14 Gen5", "采购部", "在用", "2024-08-21", "2027-08-20"],
                            ["CW-NB-0117", "MacBook Pro 14", "市场部", "维修中", "2024-11-02", "2027-11-01"],
                            ["CW-NB-0123", "ThinkPad T14 Gen3", "法务部", "闲置", "2023-06-15", "2026-06-14"],
                            ["CW-NB-0131", "ThinkPad X13 Gen4", "信息技术部", "备用机", "2024-02-18", "2027-02-17"],
                            ["CW-NB-0132", "ThinkPad X13 Gen4", "信息技术部", "备用机", "2024-02-18", "2027-02-17"],
                        ],
                    },
                    {
                        "name": "显示器",
                        "rows": [
                            ["资产编号", "使用部门", "型号", "尺寸"],
                            ["CW-MN-0201", "研发中心", "U2724D", "27英寸"],
                            ["CW-MN-0202", "研发中心", "U2724D", "27英寸"],
                            ["CW-MN-0203", "研发中心", "U3224KB", "32英寸"],
                            ["CW-MN-0204", "财务部", "P2425H", "24英寸"],
                        ],
                        "fill": [(1, 1, 3)],
                    },
                    {
                        "name": "内部-待核对",
                        "hidden": True,
                        "rows": [
                            ["资产编号", "型号", "使用部门"],
                            ["CW-NB-0199", "ThinkPad Z16", "董事会办公室"],
                        ],
                    },
                ],
            },
            {
                "id": "DEV-ASSET-LOAN",
                "format": "md",
                "title": "备用设备借用规定",
                "features": ["markdown"],
                "blocks": [
                    ("h", 1, "备用设备借用规定"),
                    ("p", DISCLAIMER),
                    ("ul", [
                        "信息技术部为临时需要的员工提供备用笔记本，借用须经部门负责人审批。",
                        "备用笔记本借用期最长 30 天，到期可续借一次，续借期 15 天。",
                        "归还时须删除个人文件，由信息技术部恢复出厂设置并核验后办结。",
                        "借用设备丢失的，须在 24 小时内报告服务台，并按设备残值赔偿。",
                    ]),
                ],
            },
        ],
        "cases": [
            C("mf-dev-d06-1", "exact_term_numeric", "资产编号 CW-NB-0117 是什么型号？现在是什么状态？",
              "MacBook Pro 14，使用部门市场部，当前状态为维修中。",
              [A("DEV-ASSET-LEDGER", "CW-NB-0117 | MacBook Pro 14 | 市场部 | 维修中")],
              ["MacBook Pro 14", "维修中"]),
            C("mf-dev-d06-2", "exact_term_numeric", "法务部那台 ThinkPad T14 的保修什么时候到期？",
              "资产 CW-NB-0123（ThinkPad T14 Gen3，闲置）的保修于 2026-06-14 到期。",
              [A("DEV-ASSET-LEDGER", "CW-NB-0123 | ThinkPad T14 Gen3 | 法务部 | 闲置 | 2023-06-15 | 2026-06-14")],
              ["2026-06-14"]),
            C("mf-dev-d06-3", "exact_term_numeric", "显示器 CW-MN-0203 是哪个部门在用？多大尺寸？",
              "研发中心在用，型号 U3224KB，32 英寸。",
              [A("DEV-ASSET-LEDGER", "CW-MN-0203 | 研发中心 | U3224KB | 32英寸")],
              ["研发中心（合并单元格展开后的部门）", "32 英寸"]),
            C("mf-dev-d06-4", "multi_part", "借备用笔记本最长能借多久？到期了还能续吗？",
              "最长 30 天，到期可续借一次，续借期 15 天；借用需部门负责人审批。",
              [A("DEV-ASSET-LOAN", "备用笔记本借用期最长 30 天，到期可续借一次，续借期 15 天。")],
              ["30 天", "续借一次 15 天"]),
            C("mf-dev-d06-6", "exact_term_numeric", "信息技术部现在有几台备用笔记本？编号是什么？",
              "台账中有 2 台备用机：CW-NB-0131 与 CW-NB-0132（ThinkPad X13 Gen4）。",
              [A("DEV-ASSET-LEDGER", "CW-NB-0131 | ThinkPad X13 Gen4 | 信息技术部 | 备用机"),
               A("DEV-ASSET-LEDGER", "CW-NB-0132 | ThinkPad X13 Gen4 | 信息技术部 | 备用机")],
              ["2 台", "CW-NB-0131、CW-NB-0132"]),
            R("mf-dev-d06-7", "资产编号 CW-NB-0199 分配给了哪个部门？",
              "可见的资产台账中没有 CW-NB-0199，无法基于知识库回答它分配给了哪个部门。",
              ["DEV-ASSET-LEDGER"], [NO("给出隐藏表中的部门")]),
        ],
    },
    # ------------------------------------------------------------ D07
    {
        "topic": "打印服务",
        "documents": [
            {
                "id": "DEV-PRINT-DRIVER",
                "format": "docx",
                "title": "安全打印驱动安装",
                "features": ["docx_auto_numbering", "docx_screenshots", "heading_styles"],
                "blocks": [
                    ("h", 1, "安全打印驱动安装（Windows）"),
                    ("p", DISCLAIMER + "安全打印要求在打印机上刷工卡后才会输出文件。"),
                    ("steps", [
                        "在软件中心搜索“澄湾安全打印”并安装驱动。",
                        "打开“设置 > 蓝牙和其他设备 > 打印机和扫描仪”，确认出现名为 CW-SecurePrint 的打印队列。",
                        {"shot": ["打印机和扫描仪", "CW-SecurePrint（默认）", "Microsoft Print to PDF"]},
                        "将 CW-SecurePrint 设为默认打印机。",
                        "首次打印后，在任意楼层的打印机上刷工卡，并选择“全部打印”。",
                        {"shot": ["欢迎，请刷卡", "待打印文件: 3", "[ 全部打印 ]  [ 逐个选择 ]"]},
                        "未释放的打印任务保留 24 小时，之后自动删除。",
                    ]),
                    ("h", 2, "常见问题"),
                    ("p", "打印机提示“配额不足”时，说明本月彩色打印配额已经用完，须由部门负责人在服务门户审批追加配额。"),
                ],
            },
            {
                "id": "DEV-PRINT-NOTICE",
                "format": "pdf",
                "title": "打印服务公告（2026年第3季度）",
                "features": ["pdf_two_column"],
                "blocks": [
                    ("h", 1, "打印服务公告（2026年第3季度）"),
                    ("p", DISCLAIMER),
                    ("cols",
                     ["一、设备更换：3 号楼 5 层的打印机已于 9 月 8 日更换为新型号，旧设备停止服务，打印队列名称保持不变。",
                      "二、双面打印：黑白打印默认双面输出，如需单面，请在驱动的打印首选项中手动选择“单面”。"],
                     ["三、彩色配额：彩色打印配额为每人每月 1000 页，每月 1 日重置，超出须审批追加。",
                      "四、故障报修：打印机卡纸时请勿自行拆机，请拨打服务台分机 8021 报修。"]),
                ],
            },
        ],
        "cases": [
            C("mf-dev-d07-1", "docx_steps_screenshot", "装完安全打印驱动后，应该能看到什么名字的打印队列？接下来要做什么？",
              "应出现名为 CW-SecurePrint 的打印队列（第 2 步），接着把它设为默认打印机（第 3 步）。",
              [A("DEV-PRINT-DRIVER", "确认出现名为 CW-SecurePrint 的打印队列。"),
               A("DEV-PRINT-DRIVER", "将 CW-SecurePrint 设为默认打印机。")],
              ["CW-SecurePrint", "设为默认打印机"]),
            C("mf-dev-d07-2", "docx_steps_screenshot", "发出打印任务以后，怎样才能拿到打印好的文件？",
              "在任意楼层的打印机上刷工卡，选择“全部打印”。",
              [A("DEV-PRINT-DRIVER", "首次打印后，在任意楼层的打印机上刷工卡，并选择“全部打印”。")],
              ["在打印机上刷工卡", OPT("选择“全部打印”"), OPT("任意楼层的打印机都可以")]),
            C("mf-dev-d07-3", "docx_steps_screenshot", "打印任务发出去一直没去取，会怎样？",
              "未释放的打印任务保留 24 小时，之后自动删除。",
              [A("DEV-PRINT-DRIVER", "未释放的打印任务保留 24 小时，之后自动删除。")],
              ["24 小时后自动删除"]),
            C("mf-dev-d07-4", "pdf_table_columns", "黑白打印默认是单面还是双面？想打单面怎么办？",
              "默认双面；需要单面时在驱动的打印首选项中手动选择“单面”。",
              [A("DEV-PRINT-NOTICE", "黑白打印默认双面输出，如需单面，请在驱动的打印首选项中手动选择“单面”。")],
              ["默认双面", "打印首选项选单面"]),
            C("mf-dev-d07-5", "pdf_table_columns", "3 号楼 5 层的打印机是什么时候换的？打印队列要改吗？",
              "9 月 8 日更换为新型号，打印队列名称保持不变。",
              [A("DEV-PRINT-NOTICE", "3 号楼 5 层的打印机已于 9 月 8 日更换为新型号，旧设备停止服务，打印队列名称保持不变。")],
              ["9 月 8 日", "队列名称不变"]),
            C("mf-dev-d07-6", "multi_part", "彩色打印每个月有多少页配额？用完了怎么办？",
              "每人每月 1000 页，每月 1 日重置；用完时须部门负责人在服务门户审批追加。",
              [A("DEV-PRINT-NOTICE", "彩色打印配额为每人每月 1000 页，每月 1 日重置"),
               A("DEV-PRINT-DRIVER", "须由部门负责人在服务门户审批追加配额。")],
              ["每人每月 1000 页", "部门负责人在服务门户审批追加"]),
            C("mf-dev-d07-7", "pdf_table_columns", "打印机卡纸了应该怎么处理？",
              "不要自行拆机，拨打服务台分机 8021 报修。",
              [A("DEV-PRINT-NOTICE", "打印机卡纸时请勿自行拆机，请拨打服务台分机 8021 报修。")],
              ["勿自行拆机", "分机 8021"]),
            C("mf-dev-d07-8", "docx_steps_screenshot", "打印机刷卡界面上，除了“全部打印”还有什么选项？",
              "截图显示还有“逐个选择”。",
              [A("DEV-PRINT-DRIVER", "首次打印后，在任意楼层的打印机上刷工卡，并选择“全部打印”。")],
              ["逐个选择（只出现在截图里）"], requires=["vision"]),
            R("mf-dev-d07-9", "可以用手机直接连公司打印机打印吗？",
              "资料没有说明能否用手机直接连公司打印机打印，无法基于知识库回答。",
              ["DEV-PRINT-DRIVER", "DEV-PRINT-NOTICE"], [NO("编造手机打印步骤")]),
        ],
    },
]
