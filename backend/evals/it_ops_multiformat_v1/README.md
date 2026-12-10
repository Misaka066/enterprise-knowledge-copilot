# 多格式企业 IT 评测集 it_ops_multiformat_v1

批次二B（G-04、Q-11）新增的评测集，版本 `1.1.1`，制度快照 `2026-09-01`，评测业务日期固定为 `2026-09-15`。

- 内容：AI 编写的**全虚构**资料，组织为“澄湾示例集团”。人员、号码、域名、地址、制度和数字都是合成的。
- 数据来源：没有使用真实业务数据；生成时没有调用任何外部模型。
- 核验状态：已通过规则校验（`validate.py`）和解析校验（`backend/tests/test_multiformat_suite.py`）。**标准答案还没有经过人工逐题核对**，owner 按 D-08 抽检之前，不算已核验的 gold。

旧的 `resume_it_ops_v1`（CV-02）和 `real_provider_it_ops_v1` 不变。本集是新增的，不替换它们。

## 为什么要有它

主报告 Q-11 指出，旧语料全是 Markdown，里面没有联系方式，也没有截图。所以 Q-01 至 Q-04、Q-09 在旧评测里一条都暴露不出来。本集的 40 份文档覆盖了那些路径：

| 格式 | 份数 | 覆盖点 |
| --- | ---: | --- |
| PDF | 14 | 单栏、双栏、带框线表格、扫描页（无文字层）、长文档 |
| DOCX | 9 | Heading 样式、手工标题（“一、”加粗）、自动编号（每个列表从 1 重新编号）、步骤之间的行内截图、长文档 |
| XLSX | 5 | 多个工作表、合并单元格、隐藏工作表 |
| CSV | 4 | UTF-8 逗号分隔；GB18030 分号分隔 |
| Markdown | 8 | 对照组 |

其他设计点：

- **企业联系方式**：服务台邮箱、内网 IP、值班手机和服务账号都写进了知识库白名单（`manifest.json` → `knowledge_base.redaction_allowlist`，按 D-01），期望答案里原样保留。个人手机和私人邮箱会被脱敏，问到时应当拒答。
- **多版本**：
  - 差旅标准、密码策略、设备报废各有一份已过期的旧版和一份现行新版；
  - 新版用 `applicability.supersedes` 替代旧版；
  - 评测日期固定为 `2026-09-15`，所以旧版只起干扰作用。
- **只能靠视觉的内容**：截图里的版本号、扫描页上的读数只以像素形式存在。
  - 带扫描页的 PDF（`DEV-DC-INSPECTION`，4 页文字加 1 页扫描）本身标了 `requires: ["vision"]`。没有 OCR 时，入库质量门禁会判 `ocr_expected_but_missing`，整份文件都不入库，文字页上的内容也用不了。
  - 共 6 道题标了 `requires: ["vision"]`：
    - 截图内容 4 题；
    - 锚在这份 PDF 上的 2 题。
  - 加载器和校验器要求：锚在视觉专用文件上的题，自身也必须标同样的要求。
  - 运行时如果没有启用真实的视觉/OCR：
    - harness 不入库这份文件，也不运行这些题；
    - 在结果的 `skipped_cases` 与 `fixture_notes` 里列出；
    - dev 实际运行 95 题，holdout 实际运行 49 题。
  - 截图题的锚点指向截图所属的步骤。

## 分组与题量

| 类别 | dev | holdout |
| --- | ---: | ---: |
| 精确术语与数字 `exact_term_numeric` | 20 | 10 |
| 联系方式与网络参数 `contact_network` | 9 | 7 |
| DOCX 编号步骤与截图 `docx_steps_screenshot` | 11 | 6 |
| PDF 表格与双栏 `pdf_table_columns` | 11 | 5 |
| 长文档跨章节 `long_document` | 11 | 6 |
| 多版本与近似干扰 `version_distractor` | 11 | 6 |
| 多子问题 `multi_part` | 13 | 4 |
| 应拒答 `unanswerable` | 14 | 6 |
| 合计 | 100 | 50 |

- 分组单位是主题：dev 有 14 个主题、28 份文档，holdout 有 6 个主题、12 份文档，两组不共享文档。
- 每个 split 单独建一个知识库。
- 调参只用 dev；holdout 冻结，只在参数冻结之后用来确认。
- 与计划 6.1 的建议配额相比，联系方式、PDF 表格和多子问题的题数有增有减，总数仍是 150。

## 用例格式

与 `resume_it_ops_v1` 相同：

- 锚点是 `{document_id, quote}`，`quote` 是文档原文的连续片段；
- harness 把 `document_id` 换成入库后的文档 id，交给 `run_eval` 在运行时绑定片段（W-05）；
- 拒答题没有正证据，`evidence_anchors` 为空；
- 参考答案（`expected_answer`）与评分规则（`scoring_rubric`）分开写（`1.1.0` 起）：
  - 参考答案是一个好回答的样子；拒答题的参考答案也写成回答本身（“资料没有……，无法基于知识库回答。”），不再写“应拒答”这类指令；
  - 评分规则决定判定：`required` 必答要点、`optional` 可提及要点（源码里写 `OPT(...)`，不作要求）、`forbidden` 禁止情形（源码里写 `NO(...)`，出现即判错）；
  - 每道拒答题的必答要点第一条固定为“明确说明资料中没有该信息、无法基于知识库回答”，系统统一拒答句满足该要求；
  - 评分规则随题目入库（`eval_questions.scoring_rubric`），并计入数据集哈希；answer correctness judge（`eval-judge-v3`）按规则判定，参考答案里规则以外的内容不作要求；
  - 必答要点只写问题明确问到的内容，参考答案里的补充（前提、理由、附加信息）列为可提及（`1.1.1` 逐题整理；`1.1.0` 直接沿用了人工抽检用的要点，其中不少是问题没问的内容）；
  - 两者都不送进被测系统。

## 生成与校验

在 `backend/` 目录下执行：

```sh
uv run --locked python evals/it_ops_multiformat_v1/generate.py   # 从规格重新渲染，结果确定
python3 evals/it_ops_multiformat_v1/validate.py                  # 标准库校验
PYTHONPATH=. uv run --locked pytest -q tests/test_multiformat_suite.py
```

- 规格文件：`corpus_dev_a.py`、`corpus_dev_b.py`、`corpus_holdout.py` 与 `suite_meta.py`。
- 二进制文件、`manifest.json`、`rag_cases.json`、`agent_cases.json`、`source_text/` 都是生成产物，不要手改。
- 改动规格后必须升级 `version`：数据集哈希会变，原来的基线也就不再适用。

解析校验会用应用本身的解析器（balanced）和脱敏规则逐条查找锚点。用 `fast` 解析时，PDF 表格里的证据会丢失，测试也把这一点固定了下来（Q-02）。所以评测前，隔离库的 `parser_profile` 要设为 `balanced`，runtime fingerprint 也会记录它。

## 运行

```sh
PYTHONPATH=. <run>/tools/real-eval-env.sh uv run --locked python -m scripts.real_provider_eval \
    --suite evals/it_ops_multiformat_v1 --split dev --bootstrap --allow-existing-fingerprints \
    --baseline evals/baselines/it_ops_multiformat_v1.dev.json --write-candidate \
    --candidate <run>/evidence/it_ops_multiformat_v1.dev.candidate.json --output-dir <run>/evidence/dev
```

- 候选模型和 judge 不能是同一家族（Q-11，strict 模式由 `model_family` 检查）。
- review bundle 含分类指标和人工抽检清单：按 source run id 固定抽出 20%，加上 judge 与流水线自身信号互相矛盾的全部题目。
- 基线沿用三段式：生成候选 → owner 评审 → 独立提升。
