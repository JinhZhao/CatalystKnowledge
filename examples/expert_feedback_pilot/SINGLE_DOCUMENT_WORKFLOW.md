# 单篇文献通用工作流（P5-S02.9）

> 入口：`tools/pilot_single_doc_workflow.py` ｜ 范围：一篇正文 + 该篇的 SI/附件 → 一篇的完整知识档案与专家审查页
> 本文写给"接手做工程化的团队"，不描述科研结论本身；科研结论看每篇的 `final_review.html`。

---

## 1. 输入组织方式

- 文献包定义在 `reports/test_set_manifest.json` 的 `papers[]`：每条含 `document_id`、`main_file`、`files[]`（`role` 区分正文与补充材料）。
- 入口按 `--document-id` 把该篇的**全部附件并进同一个文献包**（正文 + SI + 其他已确认附件 = 一篇），并为该篇单独落一个工作区 `<--workspace-root 值>_<DOC>/`（默认前缀 `output_s029`，本轮端到端验证用 `output_s031` → `output_s031_FU003/`）。
- P01 把选中的文件逐件重算 SHA256 与清单声明比对，写进 `p01_input_report.json`；`source_status` 只有 `PRESENT` / `SOURCE_MISSING` 两态。
- **缺 SI 的处理是硬规定**：标 `SOURCE_MISSING`，正文里对 SI 的引用不算已读取，相关类别记 `NOT_EXTRACTED`，不停止正文抽取，也不补造。
- 历史产物不被改写：整条链靠进程级环境变量重定向。通用面 `P5_OUTPUT_DIR`／`P5_MANIFEST`／`P5_IR_DIR`／`P5_KNOWLEDGE_ROOT`；严格出口 `P5_U12C_SOURCE_ROOT / _STAGE / _FIRST / _REPAIR`；P07 全文档案 `P5_P031_*`；P08 `P5_P033_*` + `P033_OUT_DIR`；P09 `P5_NORM_*`；P10 `P5_ORA_*`；P04 `P5_SEVEN_OUT`；P05 `P5_SQ_OUT`。**这些变量只在入口子进程里设**，绕过入口直接跑单件脚本时它们取默认值，会把产物写进历史工作区的 `_work/`（见 §7 第 0 条）。工作区名必须以 `output` 开头，否则 `pilot_final_export.discover_layers()` 认不到血缘。

## 2. 固定工作流与模块调用顺序

十阶段固定（`STAGES = P01,P02,P03,P04,P07,P08,P09,P10,P05,P06`），**不因某篇的问题临时加抽取任务**；阶段失败即停链并把原因写进台账，不用空产物伪造后续。

| 阶段 | 名称 | 实际调用 | 付费 |
|---|---|---|---|
| P01 | 完整文献输入与解析 | `pilot_workflow.py --stage preprocess` | 否 |
| P02 | 专家知识路由 + 结构化抽取 + 严格出口 | `pilot_workflow.py --stage route` → `pilot_llm_workflow.py --stage preflight,extract` → `auto_recovery_engine.build_recovery_run` → `pilot_final_export.py` | 是 |
| P03 | 实体规范化、事实整理与图谱构建 | `pilot_entity_fusion.py --documents` | 否 |
| P04 | 七类作者观点与科研认知抽取 | `pilot_epistemic_seven_category.py --stage plan,run,register` | 是 |
| P07 | 全文知识档案（K01–K12 逐项实填，即 P03.1） | `pilot_p03_fu003_fulltext.py --stage inputs` → `plan` → `run` → `register`（脚本名保留历史称谓，篇目由 `P5_P031_DOC/SI_DOC/PREFIX` 参数化） | 是 |
| P08 | 最终知识档案合并（P03.3） | `pilot_p033_fu003_final.py --stage all` | 否 |
| P09 | 规范化实体/事实/认知/关系整理（NORM-P01～P04） | `pilot_norm_fu003.py --stage p01` → `p02` → `p03` → `p04` | 否 |
| P10 | 候选关系分层与开放关系准入 | `pilot_open_relation_admission.py`（无 stage 参数） | 否 |
| P05 | 大模型全文理解与科学问题提取 | `pilot_sq_three_docs.py --stage check,extract,compare,render --doc` | 是 |
| P06 | 统一知识档案整合、证据关联与 HTML 生成 | 入口内联（不打模型） | 否 |

阶段前置写死在 `NEEDS`（`pilot_single_doc_workflow.py:50-51`）：缺前置不出产物，如实记 `BLOCKED` 并写明缺哪一段——
`P07` 需要 P02+P04，`P08` 需要 P07+P04，`P09` 需要 P03+P07，`P10` 需要 P02+P03。付费阶段集合 `PAID = {P02, P04, P05, P07}`。

P02 的三个不变量：

- **追加式融合**：历史严格出口行按 `row_uid` 逐条供回并带 sha，禁止整块覆盖（`fusion_semantics = append_rowwise_only`；`block_replace` 生产路径已移除）。
- **严格出口**：首抽 run + 声明 `recovers_run` 的修复轮做 union 后，交给**未改动的** `validate_payload` 再判一次；终态只有 `VALID` / `FAILED`，不放宽 Schema、不删信息制造通过。
- **血缘显式接线**：`pilot_final_export.py` 用 `P5_U12C_SOURCE_ROOT / _STAGE / _FIRST / _REPAIR` 决定"取哪些 run、写到哪里"。入口必须按工作区 run 清单把首抽与恢复轮钉给它——不传就走默认值（`output_s026_u11e` + 共享暂存目录 `_work/u12c_stage`），工作区不会生成 `final_knowledge`，下游读到 0 行。`--reuse P02` 时同样离线重算而非跳过出口。

P05 的四条规矩（FU001 首批付费跑出来的，违反任一条都会把已付费的批次读成 0 次调用）：

- **`--stage check` 必须按 `--doc` 过滤**：`stage_check()` 原先固定扫全部三篇，单篇工作区里别篇的 IR 不在盘上就 `FileNotFoundError` 退出，`sq/SQ_INPUT_CHECK.json` 不生成；而 `stage_render` 第一件事就是硬读这个文件 → 链条最后一步崩，前面已付费的调用全部拿不到出口件。
- **续跑按请求文本判等，不按编号存在与否**：`load_payload(cid)` 只看 `{cid}_payload.json` 在不在，会把"输入已变但编号相同"的旧答案当成已跑过直接复用（上游分片补读后 SQ/CMP 的输入必然变）。用 `resume_payload(run_root, cid, msgs)`：逐字比对 `{cid}_messages.txt`，不等则把旧的 `_payload/_messages/_raw` 整件移进 `run_root/superseded/<时间戳>/`（不删）并重新发起。
- **触顶分片不重发整片**：`finish_reason=length` 且 `content_length=0` 是模型把 48000 reasoning token 吃满，重发同一分片只会再烧一次同量 token。台账里登记过 `LLMOutputTruncated` 的分片，续跑时直接按半预算（`max(1200, MAX_CHARS // 2)`）拆子片补读，子片再触顶不递归。
- **成本口径取逐调用台账面**：SQ 产物的 `cost` 块要 render 成功才落盘，按产物读会把已付费批次记成 0。入口用 `sq_run_cost()` 扫工作区内该篇所有 `runs/<doc>_*/{call_ledger,compare_call_ledger}.json`，跳过 `SKIPPED_ALREADY_ON_DISK` 累加，并把取证面（`cost_face`）、逐调用明细和触顶缺口（`read_gaps`）一起写进台账。

P07–P10 接入统一入口时的五条规矩：

- **P07 自带受保护资产闸门**：`pilot_p03_fu003_fulltext.py` 的 `protected_assets_and_framework_unchanged` 检查会重算 12 件输入的 SHA256 与 `inputs_manifest.json` 声明比对，并扫 REPO 的 `src/scripts/tests/config` 里 mtime 晚于本次核验基线的 `.py/.yaml` 文件。含义是**跑 P07 期间不得改这些目录**，否则该格直接 FAIL——这是设计出来的现场证据，不是误报。
- **P07 自动续跑**：`resume_run = None if --force-new-run else 最近一个 run`（`pilot_single_doc_workflow.py:984`），续跑把 `--run-dir` 钉给脚本；同篇多次运行不会各起一个新预算池。`--reuse P07` 且不给 `--allow-llm` 时，若工作区没有可续的全文 run 就记 `BLOCKED`，不会偷偷重发付费调用。
- **P07 的底块是 P02 严格层 union，不是出口投影**：人读出口表会改名、丢字段、跨块重复，拿它当融合底块会让**未改动的** `validate_payload` 报假红。
- **P08 的自检件红面是 `red` 清单**：`_p033_self_check.json` 由 `pilot_p033_fu003_final.py:1506-1528` 写出，结构是 `{red, notes, judgement_ledger, html, unresolved_issues, ...}`，**没有 `checks[]`**。入口早期按 `checks[].verdict == "FAIL"` 取红，无论几条红都记 0（假绿）；已改为按 `red` 取数并写进 `limitations()` 呈报。修复前启动的批次，其 P08 台账条目仍是旧面，需要离线重跑 `--stage P08,P06`（0 付费）才能重出台账面。
- **P09/P10 一律离线**：两者 `add_cost` 都写死"0 次 LLM 调用"（规则与回盘核对）。P10 需要先在工作区里认出血缘（`llm_extractions/llm_run_*`），认不到就 `BLOCKED` 并说明"分层需要一个明确的关系来源面，不拿历史批次冒充本篇"。

## 3. 各阶段输入 → 输出

| 阶段 | 输入 | 输出（工作区内） |
|---|---|---|
| P01 | `reports/test_set_manifest.json` + 原始 PDF/DOCX | `input/package_manifest.json`、`preprocessing_manifest.json`、`document_ir/*_document_ir.json`、`p01_input_report.json`（元素普查 + 表格缺口诊断） |
| P02 | IR + 路由资产 | `route_plans/`、`llm_extractions/<run_id>/`、`auto_recovery/`、`final_knowledge/{records,relations,evidence,unresolved}.jsonl` |
| P03 | P02 严格出口 | `entities/`（实体、事实、疑似重复候选、四层关系） |
| P04 | IR + P03 实体/事实索引 | `epistemic_seven/{epistemic_seven_items,rejected,category_status}.jsonl` + `manifest.json` + `runs/<run_id>/call_ledger.json` |
| P07 | P02 严格出口 + P04 认知 + IR + 冻结模板 + 独立参考事实集 | `p031_fulltext/{<DOC>_complete_knowledge.json,_p03_self_check.json,<DOC>_coverage.csv,inputs_manifest.json}`、`p031_fulltext/runs/run_*/`、暂存 `_work/p031_stage/` 与 `_work/p031_fusion_stage/` |
| P08 | P07 档案 + P04 + P03 + IR（P03.2 评价面**未接入**，按面记 `NOT_RUN`） | `p033_final/{final_knowledge.json,_p033_self_check.json,FINAL_REPORT.md}` + 若干 CSV |
| P09 | P03 实体 + P07 档案 + P08 档案 + 七类认知 + IR | `normalized/{final_knowledge_v2.json,final_relations_v2.jsonl,final_evidence_v2.jsonl,canonical_facts.jsonl,cognition_knowledge.jsonl}` + 8 张 CSV |
| P10 | P02 严格出口 + P03 图谱 + 首抽/恢复 payload | `open_knowledge/{open_relations.jsonl,candidate_links.jsonl,relation_admission_ledger.jsonl,open_knowledge_manifest.json}` |
| P05 | IR + P02/P03 出口 + 冻结模板 | `sq/SQ_<DOC>.json`、`<DOC>_scientific_questions.md`、`<DOC>_scientific_questions_review.html` |
| P06 | 前九阶段产物 | 9 件交付：`final_knowledge.json`、`final_entities.jsonl`、`final_facts.jsonl`、`final_relations.jsonl`、`final_evidence.jsonl`、`final_cognition.jsonl`、`final_scientific_questions.json`、`final_review.html`、`FINAL_REPORT.md`；并刷新统一索引 `EXPERT_REVIEW_INDEX.html` |

台账：`runs/workflow_ledger.json` — 逐阶段状态、来源（`FRESH` / `CACHE_REUSE`）、产物 sha、以及 `cost_by_stage`（本轮真实调用与"复用产物自带的历史调用"分列，总账现算）。

读数陷阱：`final_knowledge/manifest.totals.per_document` 只描述**首抽 + 恢复轮**这条血缘面；历史严格出口按 `row_uid` 供回的行（例如 SI 那批）只出现在 `records.jsonl` 的行面上。报"本篇有多少条"必须指明取哪个面，否则同一篇会有两个都对但不同的数。

另两处会静默读成空：① 出口 `manifest.json` **顶层没有 `fusion_semantics`**（三份历史出口都一样），它只在导出脚本的 stdout 和行级 `lineage` 字段里——查追加式融合有没有回归，读 `records.jsonl` 每行的 `lineage` / `strict_gate`，别读 manifest；② P08 自检件 `_p033_self_check.json` 的红项面叫 **`red`（字符串清单）**，没有 `checks[]`，按 `checks[].verdict` 取红会恒得 0。

## 4. 实际使用的专家知识资产

版本随 `pilot_config.yaml` 与产物台账，不写死在文档里：

| 资产 | 路径 | 本轮实际版本 |
|---|---|---|
| Schema | `proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml` | 0.4.1-candidate |
| Runtime 注册表（含 5 类抽取 Profile） | `docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml` | 0.4.0-candidate |
| 词条库 | `docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl` | 1278 条索引词条 |
| 路由设计 | `docs/expert_feedback/P3_ROUTING_DESIGN.md` | 精确名 + 别名扫描，无模糊匹配、无 LLM 参与路由 |
| 全文理解规程 | `output_s027/sq_three_docs/{SQ_TEMPLATE.json,SQ_EXTRACTION_SKILL.md}` | 10 字段中文科学问题卡（冻结资产，逐件带 sha 复制进工作区） |

Profile 集合固定为：`catalyst_composition_and_preparation`、`characterization_measurement`、`reaction_performance_measurement_chain`、`mechanism_argument_and_evidence`、`solid_state_nmr_peak_and_assignment`。每篇命中的 Profile 数、路由数、专家关系任务数都记在 P02 台账的 `routes` 里。

## 5. 统一执行命令

```bash
# 全链（付费阶段必须显式批准）
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage all --allow-llm

# 端到端验证批次：另起工作区前缀，落 <root>_<DOC>/，完全不复用历史抽取
python -X utf8 tools/pilot_single_doc_workflow.py --document-id FU003 \
  --workspace-root output_s031 --stage all --allow-llm

# 只跑某阶段；三篇用同一条入口、同一阶段序
python -X utf8 tools/pilot_single_doc_workflow.py --document-id FU001 --stage P02 --allow-llm

# 阶段子集的正确用法是「在同一工作区内原地补跑」，不是另起 workspace-root
# （另起会重跑 P01/P02 付费阶段，且拿不到本篇已落盘的产物）。
# 2026-12-10 DOC009 实际补跑命令（P07 的 6 个单元已在 run_20261210T074047Z 落盘，
# 续跑按 --run-dir 复用磁盘 payload，实测 0 新发起调用；payload 文件 mtime 未变）：
python -X utf8 tools/pilot_single_doc_workflow.py --document-id DOC009 \
  --stage P07,P08,P09,P10,P05,P06 --allow-llm --reuse P05 \
  --reuse-exit output_s026/final_knowledge

# 离线重出档案面（0 付费）：改了 P08/P06 的代码后这样补台账
python -X utf8 tools/pilot_single_doc_workflow.py --document-id FU003 \
  --workspace-root output_s031 --stage P08,P06

# 复用历史产物：登记为 CACHE_REUSE，逐件带 sha，不重跑付费阶段
python -X utf8 tools/pilot_single_doc_workflow.py --document-id DOC009 \
  --stage P04,P05,P06 --reuse P04,P05 \
  --reuse-seven output_s027/epistemic_seven --reuse-sq output_s027/sq_three_docs

# 严格出口追加供回（历史行原样并入本工作区，再过原始 Validator）
python -X utf8 tools/pilot_single_doc_workflow.py --document-id DOC009 --stage P02 \
  --reuse P02 --reuse-exit output_s027/final_knowledge

# 只拼装命令不调模型 / 只重建统一索引 / P07 强制新 run 而非续跑
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage P02 --dry-run
python -X utf8 tools/pilot_single_doc_workflow.py --stage index
python -X utf8 tools/pilot_single_doc_workflow.py --document-id FU003 --stage P07 --force-new-run --allow-llm
```

约束：付费阶段（**P02/P04/P05/P07**）未给 `--allow-llm` 且未列入 `--reuse` 时直接 `BLOCKED`；入口先发一次同栈认证探活（`auth_gate`，`pilot_single_doc_workflow.py:271-289`：先 `lift_credential()` 再 `stage_probe()`，64 token 最小探活），红则不发起批量调用。生成上限默认 `--max-tokens 48000`（历史 24000 会把长答案截断）。`NO_PROXY` 只在**进程级**注入（`proxy_bypass()`），不改全局环境。

批次运行期间不要改 REPO 的 `src/ scripts/ tests/ config/`，也不要动 `tools/` 里本链用到的脚本——P07 的 `protected_assets_and_framework_unchanged` 会按 mtime 判"运行期间被改过"并直接报 FAIL；同仓并跑的另一个批次若改了 `tools/*.py`，本批后续阶段是**新起子进程**、会加载改后代码，须在台账旁留代码面快照（本轮为 `runs/CODE_FACE_snapshot.json` + `SCRATCH/s031_code_face_watch.csv`）。

> 记号 `SCRATCH/` = 本批次取证用的一次性本地脚本与其读数文件（**未纳入发布包**，仓库里读不到这些路径）。凡本文引用它们作证据处，读数本身已写进正文与表格，可按正文口径在盘上工件独立复算。

## 5.1 三篇批次验证状态（2026-12-10 实测）

工作区：FU003=`output_s031_FU003`（TASK-C1 全链真跑，不复用历史抽取）、FU001=`output_s029_FU001`、DOC009=`output_s029_DOC009`。
下表每一格都是**从盘上工件重算**得到的（尺子：`SCRATCH/c4_cost_union.py`、`SCRATCH/c5_rollup.py`、`SCRATCH/c3_quote_face.py`、`SCRATCH/c3_fu001_quote_face.py`、`SCRATCH/c4_html_geom.py`），不是台账自述。

| 阶段 | FU003 | FU001 | DOC009 |
|---|---|---|---|
| P01–P04 | PASS | PASS | PASS |
| P05 七类认知＋科学问题卡 | PASS（FRESH） | PASS（FRESH） | PASS（**CACHE_REUSE**，8 次历史调用供回） |
| P07 全文理解（P03.1） | PASS 14/14 自检 | PASS 13/13＋1 `NOT_CHECKED`（缺 `facts_FU001.json`） | PASS 14/14 自检 |
| P08 档案合并 | PASS | PASS | PASS |
| P09 规范化 v2 | PASS_WITH_FINDINGS（p01/p02/p03 rc=0，p04 判据落红） | PASS_WITH_FINDINGS（p01/p02 rc=0，p03/p04 判据落红） | PASS_WITH_FINDINGS（p01/p02 rc=0，p03/p04 判据落红） |
| P10 开放关系准入 | PASS | PASS | PASS（本轮起；修前 `TypeError`） |
| P06 审查 HTML | PASS | PASS | PASS（本轮起；修前 P08/P09 未跑致前置缺失） |

| 产出面 | FU003 | FU001 | DOC009 |
|---|---|---|---|
| 严格出口 records/relations/evidence/unresolved | 97/51/224/45 | 173/62/254/27 | 246/96/520/48 |
| P07 判定条目 VALID/FAILED/原文未报告 | 416＝342/74/136 | 221＝221/0/137 | 157＝137/20/74 |
| P07 候选关系（严格 Schema 外） | 10 | 18 | 9 |
| P10 关系分层（**分面报**：tier 按台账 `relation_tier` 计，行数按 `open_relations.jsonl` 计，两者不等） | STANDARD 57 / AUDIT_ONLY 18；文件 5 行**全是 STANDARD 供回件**（`standard_recovered_not_yet_in_exit=5`），真 OPEN **0**；候选边 17 | STANDARD 58 / AUDIT_ONLY 12；文件 0 行；候选边 12 | STANDARD 53 / **OPEN 18**；文件 19 行＝STANDARD 供回 1 ＋ OPEN 18；候选边 0 |
| 规范化 v2 canonical_facts / canonical_relations(EXPLICIT/CANDIDATE/UNRESOLVED) | 302 / 97＝42/10/45 | 262 / 101＝58/15/28 | 196 / 113＝53/9/51 |
| 七类认知条数 | 69 | 36 | 61 |
| 科学问题卡 | 27 | 36（正文 30＋SI 6） | 11 |
| 逐字引文：严格出口 anchors 里 ≥25 字符带 quote | 17/155＝11.0% | 47/160＝29.4% | 34/376＝9.0% |
| 逐字引文：P07 payload 锚点最宽层不命中 | 66/710＝9.3%（集中在 SYNTH-01） | 3/418＝0.7% | — |

| 成本面（逐调用并集，非台账面值） | FU003 | FU001 | DOC009 |
|---|---|---|---|
| 真实发起调用 | 51 | 38 | 24 |
| prompt / completion tokens | 683,358 / 945,378 | 380,012 / 767,994 | 356,387 / 443,832 |
| 入口台账 `cost_by_stage` 合计 | 41 / 553,009 / 661,592 | 27 / 252,702 / 542,050 | 24 / 356,387 / 443,832 |
| 差表面（运行级−台账） | **仅 P07 Δn=10**（P07 模块每轮重置并归档 `_passN_call_ledger.json`，台账只记最后一次入口调用当轮） | **仅 P02 Δn=11**（台账已记 `cached=11`，属 CACHE_REUSE 非欠计） | 全阶段 Δ=0 |
| Credits | `NOT_AVAILABLE` | `NOT_AVAILABLE` | `NOT_AVAILABLE` |

墙钟：表内 token 数是逐调用累加，`wall` 是逐调用耗时相加（FU003 4620.0s／FU001 3445.1s／DOC009 2452.0s），**不是端到端墙钟**，且本机同期有其他批次共驻（PID 20344/23652/4120/27672），因此这些秒数只作量级参考，不作性能读数。

**P09 子阶段红因拆分（2026-12-10 16:21–16:22 离线复跑后，0 付费调用）**——修前 p02 三篇都 rc=1 且是报告层崩溃，
现已三篇 rc=0（`normalized/P02_REPORT.md` 落盘）。§7 对照行三篇都是 13 条，其中按 `NOT_EXERCISABLE` 点名的条数**逐篇不同**
（取自各篇报告自己的汇总行）：FU003 3 条（P02A/FACT_INPUT_NOT_CONSERVED、P02A/MERGE_LABEL_CLOBBERED、P02B/SYSTEM_INFERRED_AS_AUTHOR）、
DOC009 同样 3 条、FU001 只有 1 条（P02B/SYSTEM_INFERRED_AS_AUTHOR）。
剩余红全部是**判据落红**（无 `Traceback`，日志三篇 `grep -c Traceback` = 0）：

- `p03 RELATION_INPUT_NOT_CONSERVED`（FU001、DOC009 红，FU003 绿）：`gate_detail` 只有 `n_duplicated`（FU001 5 项、DOC009 3 项），
  `n_missing=0`、`n_phantom=0`。回盘证伪后定性为**判据键粒度缺陷**：闸门按 `raw_id = "A|" + relation_id` 判重
  （`pilot_norm_fu003.py:3683-3695`），而严格层的 `relation_id` 是 **chunk/profile 内的局部序号**——
  `output_s029_FU001/_work/p031_stage/relations.jsonl` 58 行里 `FU001-REL0001` 出现 3 次，是三条不同关系
  （`PREPARED_BY FU001-REC0001→FU001-REC0009`／`HAS_FEATURE …→REC0005`／`HAS_VALUE …→REC0002`），
  同层 `row_uid` 58/58 全唯一。DOC009 同理（`DOC009-REL0001` 3 次，`row_uid` 53/53 唯一）。
  FU003 绿是因为它的编号面（`FU003-REL-001`…）恰好全篇唯一（42/42），**不是它的数据更干净**。
  修复方向见 §7.14；本轮**未按 `row_uid` 改键消红**。
- `p04 FINAL_ROWS_NOT_CONSERVED`（FU003、DOC009 红）：14 条对账行里只有 1 条不一致——指标"引用原文元素"
  `registry`（P03.3 声明面 `counts.elements_cited`）116 vs `product/archive/html` 112（DOC009 67 vs 61）；
  **其余 13 项并非全齐**：10 项四面齐平，3 项（事实证据映射行／关系证据映射行／关系候选行）的 `archive` 面没有对应 chip、
  取值为 `null`，闸门按"非空面才比"跳过（`gate_final_rows_not_conserved` `:5757-5768` 的 docstring 显式声明该口径），所以不计入落红。FU001 的"引用原文元素"是 76/76 齐平，故该格绿。
  完整 ruler 面只在 `normalized/final_knowledge_v2.json` 的 `gate_detail` 里——报告 `FINAL_NORMALIZATION_REPORT.md` 的
  "落红明细"行被写手 `[:600]` 截断（见 §7.14 第 4 项）。v2 的元素集是 P03.3 `ir_elements` 的**真子集**（`only_v2 = 0`；
  注意 `ir_elements` 是 `DOC/element_id` 前缀的 dict，与 v2 的裸 `element_id` 必须先去前缀才能比，否则集合看起来完全不相交），
  FU003 差 4 件：`FU003-SI1_para_00015`、`FU003_p2_e0010`、`FU003_p7_e0009`、`FU003_p9_e0024`；DOC009 差 6 件：
  `DOC009_p1_e0004`、`DOC009_p1_e0005`、`DOC009_p1_e0006`、`DOC009_p1_e0007`、`DOC009_p6_e0000`、`DOC009_p9_e0001`。
  即"P03.3 引了、v2 证据面没带到"，属跨层范围差还是漏带**未经逐条归因**，留专家与工程团队。
- `p04 STATUS_OUT_OF_DOMAIN_FINAL`（FU001 红）：4 条事实（`NRMF-0001…0004`）的 `merge_status = MERGED_SAME_FACT`
  不在终态域表 `STATUS_DOMAIN_FINAL["fact_merge_status"]`（`:4947-4948`）里，而该值是 P02A 自己的 R-F8a 同签名归并产出
  （`:2216-2218`）——**域表与产生方词表不同步**。两种读法（该状态本就不该进终态／域表漏登记）未裁定，
  本轮不扩域表；且该闸门的**逐条 id 不落盘**：产生方 `gate_status_domain_final()`（`:5885-5901`）返回的是带
  `{kind,id,value}` 的清单，但出口件 `normalized/final_knowledge_v2.json` 里只有闸门名数组 `gates`，`gate_detail` 没有这个键——
  本批只能靠外部脚本回盘定位，已并入 §7.14 第 4 项。

## 6. 已知科研质量限制

1. **严格关系数不等于知识量**：严格层要求样品—实验—结果三段齐备且端点可指认，实际新增严格关系稀少；缺口台账比通过率更能说明缺什么。
2. **表格结构层不完整**：PyMuPDF 默认 `lines` 策略对无表格线的版面（Elsevier 双栏表）检出为 0，`text` 策略把整页误判成表。表格文字仍以 PARAGRAPH 进入抽取输入（P01 的 `table_gap_diagnosis` 逐篇给出题注元素与同页数值段落数），但行列结构与表格级证据锚点缺失。
3. **光栅图未 OCR**：预处理不识别图内文字/坐标轴数值，图只能作为 FIGURE 元素被引用。
4. **证据锚点是逐字口径**：引文必须能在被发送的那个元素原文里回验（连字与断词归一后），因此 PDF 排版损伤会直接把条目打成 `FAILED`，而不是模型编造。
5. **全文理解与严格层不同源**：科学问题卡按整篇语义生成，与严格出口记录不做逐条对齐；两者不能互证。
6. **credits 不可得**：网关响应不回传计费额度，台账记 `NOT_AVAILABLE` 而不是估算值。
7. **未做模型侧升级**：抽取固定 DeepSeek-Flash、temp 0.1，本轮不自动升级模型；科学准确率未经独立人工复核，产物一律标抽取来源与判定态。
8. **`--reuse-exit` 的供回是"按 `row_uid` 折叠的追加"，不等于历史行全在**：`row_uid` 是运行内的位置性 id
   （`DOC|profile|chunk|RECORD-ID`），跨运行不稳定，所以同一 id 可能对应内容不同的行。实测（`SCRATCH/c4_reuse_loss.py`，
   按各文件真实组合键比对）：DOC009 有 42 条 unresolved、FU001 有 8 条 unresolved 整面 `rows_appended=0`；
   另有 records 4／relations 1／evidence 10 行被折叠（折叠前的字段值并不相同，例如 `DOC009-REC0002` 的
   `canonical_label` 从 "B species NMR peaks i–iv" 变成 "ICP_OES"、`DOC009_p3_e0001` 被 `DOC009_p6_e0004` 顶替）。
   **因此出口行数不能当作"历史知识已保全"的证据**，`REUSE_PROVENANCE.json` 里 `status: PASS` 与"字段与 row_uid 原样保留"
   是脚本自述，须按上面的尺子复验。
9. **逐字引文覆盖在三篇里都低，且分桶极不均**：严格出口 anchors 中 ≥25 字符带 quote 的比例 FU003 11.0%、
   FU001 29.4%、DOC009 9.0%；FU001 的引文几乎全落在 `characterization_measurement`（47/49），组成通道 24 行、
   性能链 87 行为 0；DOC009 的 `characterization_measurement` 235 个锚点里 0 条带合格 quote。首抽 payload 的 anchor
   键面本身就不齐（FU001 93 个锚点无 `quote` 键、DOC009 68 个无、恢复层 290 个里 254 个无），
   所以"引文少"首先是**绑定通道的缺口**，不是模型没读原文。
10. **P03.1 的 SYNTH 单元非逐字属批次级、不是跨篇必然**：同一把尺（`SCRATCH/c3_fu001_quote_face.py`，最宽篇级归一层）
    FU003 新批 66/710＝9.3% 不命中且集中在 SYNTH-01（该单元 96 锚点逐字层 0 命中、最宽层只救回 35），
    FU001 新批只有 3/418＝0.7%。历史 A 批 648 锚点里真找不到的是 1 条（`SCRATCH/c3_case_layer.py`）。
    **结论限定在"这批这两次调用"，不得外推为"SYNTH 通道普遍虚报引文"**；交专家复核的是 FU003 SYNTH-01/03 那 63 条。
11. **P07 全文理解没有拆分重试通道，且 `FAILED` 无原因面**：P05（科学问题卡）在触顶时会按半预算拆成子片补读
    （`pilot_sq_three_docs.py:692`、compare 侧 `:1237`，并落 `split_retries` 台账 `:1258`），
    P07 只在 `run_summary.json` 记一个 `truncated` 列表（`pilot_p03_fu003_fulltext.py:712`）就结束，不补读。
    本批三篇的 `truncated` 与 `unparsed` 实测都是空列表（FU003 9 calls／FU001 7／DOC009 6），
    而 `judgements.jsonl` 里的 `FAILED` 行（74／0／20）**没有任何原因字段**，
    所以这些失败**既不能归因为"答案太长"也不能归因为"原文没有"**——这是可观测性缺口，已列入 §7.12。
12. **`facts_FU001.json` 缺失使 FU001 的参考事实自检项落成 `NOT_CHECKED`**（13 PASS＋1 NOT_CHECKED，另两篇 14 PASS）：
    U12a 冻结参考事实集只编撰了 FU003/DOC009/FU001-SI1，FU001 正文没有——这是输入缺口，不是产物通过。
13. **P10 需要一个可认血缘的首抽 run 目录**：工作区里 `llm_extractions/llm_run_*` 为空（例如整篇 P02 走 `--reuse P02`
    且不在本工作区留 run）时 P10 直接 `BLOCKED`，不拿历史批次 payload 冒充本篇（`pilot_single_doc_workflow.py:1165-1169`）。
14. **审查页几何缺陷仍在（P06）**：卡片标题用了 slug 化的 `normalized_surface_form`（去空格、去标点），
    长标题不可断词就把卡片撑破。浏览器量 rect（`SCRATCH/c4_html_geom.py`，绑页面字节 sha16；
    读数与逐 viewport 明细在 `SCRATCH/c4_geom_three.json`，截图 `SCRATCH/c4_shot_output_s0*.png`）。
    **P09 修复后三页在 16:21–16:22 重出，旧 sha16 读数作废**，现网面为：
    FU003 `c25bdab0bbe2c1f2`（264,684 B）1280/1440 都 `scrollW=1544` 横向溢出、8 张卡被裁；
    DOC009 `b8497acd36a73455`（214,753 B）`scrollW=1452` 溢出、6 张卡被裁；
    FU001 `24d917d1cfccc867`（244,678 B）无横向溢出但 2 张卡被裁。
    三页 `imgs=0 / broken=0 / deadAnchors=0`，可见文本里各有 1 处字面量 `NOT_AVAILABLE`。
    规模：`<h4>` 标题无空格的卡片 FU003 35/269、FU001 42/255、DOC009 36/248，
    其中 >40 字符的 FU003 8、FU001 4、DOC009 7。被裁读数 FU003 8／FU001 2／DOC009 6——
    两把尺口径不同（前者离线数标题字符，后者只在 1280/1440 两个视口下测 `.card` 自身
    `scrollWidth > clientWidth + 4`），所以**不同数但同因**：撑破卡片的是无空格长串本身。
    例：`<h4>apronouncedinductionperiodofapproximately60minwasobservedfortheniceo2catalystat130cand2mpah2</h4>`，
    不是内容缺失。修在渲染层（标题用原文表面形式，匹配键只作 `data-` 属性），本轮未改。

## 7. 交给专业工程团队的问题（本轮不解决）

0. **绕过入口调阶段脚本会写历史工作区**。这些脚本的历史默认值指向 `output_s02*/_work/...`。本轮已观测到
   2026-12-10 10:25 一次直接调用 `pilot_final_export.py`（未钉 `P5_U12C_*`）重写了受保护的
   `output_s027/_work/p03_fu003_fusion_stage/` 9 件（该文件自述血缘同根：`source_root=output_s026_u11e`、
   首抽 `llm_run_20261206T002338Z`）；已验收交付面 0 sha 漂移。**走统一入口不会发生**（入口把 stage 钉进工作区）。
   工程化时应把这些默认值改成"未显式提供就报错"，而不是回落历史目录。
1. **无表格线版面的表格恢复**（MinerU `table_enable` 或专用版面模型）→ 需要一个把解析结果映射进 IR 元素/bbox/锚点的适配层。
2. **图内信息**（OCR + 曲线数字化 + VLM）与 IR 元素层的接线。
3. **P10 已参数化接入**（`P5_ORA_ROOT/_DEST/_FIRST_RUN/_REPAIR_RUNS/_FACT_DIR`），但 `_FACT_DIR` 仍固定 `PILOT/s027_real_objects`
   ——那份事实/支持/技术规范化语义表是按 FU003 编撰的，用于别篇只作结构先验，**不得当作别篇的科研结论**。
   脚本自带跨批防护：按宇宙自己的 `t02_manifest.json` 声明的输入根做结构核对，异批则把事实宇宙清空并
   在 manifest 点名 `declared_owner_batch` / `accepted: false`（`pilot_open_relation_admission.py:154-166`、`:645-651`），
   所以跑 DOC009/FU001 时该维度会显式落成"未采纳的外批宇宙"，而不是静默复用 FU003 的判决面。
4. **P03.2 科学质量评价层未接入统一入口**：其闸门分母按 FU003 写死，且产物会写受保护的历史工作区。入口对 P08 传
   `P5_P033_OPTIONAL`，把评价面按面登记成 `NOT_RUN` 而非以空值冒充已核查（见 `p08()` 与 `limitations()` 的呈报）。
5. **Assertion（作者观点）与现有 Record Types 的语义边界**仍待 PI 裁定，当前按类别旁路处理，未扩 Schema。
6. **`pilot_final_export.py` 在"首抽全 VALID 且无修复轮"的目录形状下会 `SystemExit`**，属边界缺陷，未放宽判据。
7. **复现性对照的口径前提**（交接后做同类对照必须沿用，否则结论不可比）：
   - 两侧用**同一个读数脚本**（本轮 `SCRATCH/c2_face.py` + `LAYOUTS[s027]/LAYOUTS[s031]`），只切目录形状；
   - 内容面（行数/分桶/身份键）与容器面（sha/时间/路径/run id/耗时）**分开报**，容器面差异不得写进内容差异表；
   - 身份键必须落在真实字段上（`record_id/relation_id/kid/predicate+subject_ref+object_ref`）：取不存在的字段会得到
     `predicate|None|None` 的退化集合，**判别力为零**；
   - 尺子要先过变异对照再用于报"一致"（本轮 15/15 注入按预期落点，见工作区 `runs/C2_RULER_VALIDATION.md`）；
   - 基线出口覆盖三篇 20 块，新批只管一篇 → `chunk_gate` 行数与 chunk 键集差是**范围差**，不是能力回归。
8. **批量调度、断点续跑服务、数据库与并发额度治理**——本轮刻意不做，只保证单篇链路可复现。
9. **`attach_reused_rows()` 的折叠键与审计字段要重做**（`pilot_single_doc_workflow.py:568-599`）：
   - `:582` 用 `row_uid` 单字段判重，而 `row_uid` 是运行内位置性 id，跨运行既不稳定又不唯一 →
     内容不同的历史行会被静默丢弃（实测见 §6.8），unresolved 面因该文件里 `row_uid` 常缺失而整面不追加；
     修复方向：折叠键取"产生方自己定义的身份键"（records 取 `record_id`＋规范化后的 payload 内容，
     relations 取 `predicate+subject_ref+object_ref`，evidence 取 `element_id+locator`），并且**丢弃必须落台账**，
     不能只在 `rows_appended` 里少记一个数；
   - `:589` 的 `source_sha256_before_append` 写在 per-file 循环内，四个文件覆写同一个键 → 只留最后一件的 sha；
   - `REUSE_PROVENANCE.json` 的 `status: PASS` 与 `mode: append_rowwise_only` 是脚本自述，与盘上逐条比对结果不符，
     工程化时应让该文件自带"被折叠/被丢弃行的 id 清单"，否则它不构成任何保权证据。
10. **两个"可选输入 / 载荷层形状"的硬假设（本轮已加最小容错，但根因在数据契约层）**：
    - `pilot_p03_fu003_fulltext.py:1965-1970` 在 register 报告里无条件索引 `inputs['ir_volume'][SI_DOC]`，
      篇目没有 SI/附件时 `SI_DOC` 回落成空串 → `KeyError: ''`，P07 整阶段被判 FAILED（DOC009 现场）。
      本轮改成条件渲染并显式写"本篇无 SI/附件输入，不伪造数值"（改后 sha16 `7b7c231ea324652d`）。
      根治应在 inputs 层声明 `si_applicable`，而不是让报告层猜。
    - `pilot_open_relation_admission.py:223-253` 的 `payload_rows()` 假定"选了 payload 层就同时有 list 型
      `records`/`relations`"。恢复层部分 chunk 把 payload 写成计数摘要（`records` 是 int）→
      `TypeError: 'int' object is not iterable`，P10 整阶段 FAILED。本轮改成"按哪一层有 list 型 `records` 选 body"，
      并新增 `PAYLOAD_SHAPE` 观察面写进 `manifest.self_checks.payload_shape_anomalies`（改后 sha16 `a695a6dceb456ef6`）：
      **换层必须点名，不许静默跳过**。DOC009 实测该清单命中 1 件
      （`auto_recovery/recovery_run_20261210T072941Z/DOC009/reaction_performance_measurement_chain/chunk_001.json`，
      `resolution: switched_to_list_layer`）。根治要问：恢复层为什么会在同一目录里混放"载荷"与"计数摘要"两种文件形状。
11. **本批次的代码面披露（数字须按此校正）**：`tools/` 下当天（2026-12-10）有 **10 个脚本被写过**（按盘上 mtime 枚举，
    尺子：`os.stat` + `sha256`，全部 10 个都在统一入口的调用面上），因此同一工作区里不同阶段是不同代码面产出的——

    | 脚本 | mtime | sha16 | 本批可否确证改动内容 |
    |---|---|---|---|
    | `pilot_workflow.py` | 08:35:06 | `a693c9f3b12a92c7` | 早于三批开始，属 TASK-B 收口前的改动 |
    | `pilot_epistemic_seven_category.py` | 08:36:53 | `8ef30a5cdcbefaae` | 同上 |
    | `pilot_llm_workflow.py` | 08:58:29 | `368402cef83c4169` | 落在 DOC009 窗口内；**本窗未核对改动归属** |
    | `pilot_sq_three_docs.py` | 10:45:26 | `bce27e6143d8d8be` | 落在 DOC009/FU001 窗口内；对应 §2 的 P05 四条规矩（`--doc` 过滤／续跑判等／分片补读／成本口径），**本窗未逐处比对** |
    | `pilot_final_export.py` | 12:13:37 | `5c02d7607a204a67` | 落在 DOC009/FU001 窗口内；**本窗未核对改动归属** |
    | `pilot_p033_fu003_final.py` | 13:27:57 | `8c2967c74133c1ec` | 可确证：`write_html` 缺件容错（§7 第 10 条同族） |
    | `pilot_single_doc_workflow.py` | 13:57:36 | `ae70bafdfd1badfe` | 可确证：P08 `final_report_face` 回盘重算（见 §2 P08 规矩） |
    | `pilot_p03_fu003_fulltext.py` | 15:55:47 | `7b7c231ea324652d` | 可确证：SI 缺件守卫（`:1965-1970`） |
    | `pilot_open_relation_admission.py` | 16:01:22 | `a695a6dceb456ef6` | 可确证：payload 形状容错（`:223-253`） |
    | `pilot_norm_fu003.py` | 16:20:27 | `aa743155081a9995` | 可确证：P09 报告层键面容错（§7.14 第 1 项） |

    按各批 ledger 的执行窗（DOC009 08:55:17–16:22:05、FU001 09:14:00–16:21:55、FU003 12:23:58–16:21:44，均为本地时刻）算，
    **窗口内被改过的脚本数分别是 DOC009 8 个、FU001 7 个、FU003 5 个**。报"本批代码面"时必须同时给窗口，
    否则"6 个／10 个／5 个"都对但不同尺。
    为消除混面，FU003/FU001 在第一批补丁落地后**离线重跑过一遍 P08→P09→P10→P06（0 付费调用）**，
    `pilot_norm_fu003.py` 修好后三篇又在 16:21–16:22 **第二次离线重跑 `--stage P09,P06`（同样 0 付费）**；
    内容面／容器面分开对账（`SCRATCH/c4_before_offline_rerun.json`）：
    数据行件（`open_relations.jsonl`、`relation_admission_ledger.jsonl`、`final_records.csv`）**逐件字节不变**，
    说明上述容错不改变任何判决；变化的只有 `generated_at`（每份 `final_knowledge.json` 仅 1 处，字节数不变）、
    `FINAL_REPORT.md`（同尺寸）、manifest/HTML 增出的 `payload_shape_anomalies` 键（约 +33/+60 字节），
    以及第二次重跑重出的三页审查 HTML（§6.14 的新 sha16）和 `normalized/P02_REPORT.md`（原先根本没落盘）。
    第二次重跑后成本三面复算（`SCRATCH/c4_cost_union.py` → `SCRATCH/c4_cost_union_after_p09fix.txt`）**逐项不变**：
    FU003 逐调用 51/683,358/945,378 vs 台账 41/553,009/661,592（仅 P07 Δn=10）、
    FU001 38/380,012/767,994 vs 27/252,702/542,050（仅 P02 Δn=11）、
    DOC009 24/356,387/443,832 vs 同值（全阶段 Δ=0）。
    三篇台账 `cost_by_stage` 只有 `P02/P04/P05/P07/P08/P09/P10` 七个键，其中 P08/P09/P10 为 `n=0`；
    **P01/P03/P06 不在成本面上**（入口没给它们登记），所以不能说"P06 花费为 0"，只能说"入口未记"——
    离线重算阶段确实未发起调用，但证据是 payload/产物的 mtime 与 0 条新增调用行，不是这张表。
12. **P07 的 `FAILED` 要落结构化原因码**：`_work/p031_stage/judgements.jsonl` 的失败行没有 `failure_reason`，
    只有判定态本身，导致下游（报告、缺口台账、专家分诊）无法区分"锚点回盘失败／字段不合契约／答案没读完"三类病。
    工程化时应复用严格层的错误码口径（结构化 code，不做字符串匹配），并把每类原因的可判别样本各留一条进自检。
13. **入口台账的读数坑（写报表前必读）**：
    - `cost_by_stage` 只记**最后一次入口调用当轮**的成本，同一阶段重跑会覆盖旧值 → 续跑后看到的可能是 0；
    - `SKIPPED_ALREADY_ON_DISK` 行没有 `kind` 字段，按 kind 分桶会漏计，且这类行**不是付费调用**；
    - SQ 模块（P05）的 ledger 是**跨轮累计**（`_pass_snapshots/*` 是终态件的真子集，相加会重复计），
      而 P07 模块**每轮重置**并归档 `_passN_call_ledger.json`（各轮独立付费）——两种口径不能共用一把尺；
    - P02 首抽只有 `run_manifest.json` 顶层聚合面值且没有 `wall_seconds`（要回落 `request_metrics_coverage.elapsed_ms_sum`），
      恢复轮只有 `totals` 子对象；P04 的 `llm_calls_made` 含 1 次 `gateway_probe`（不进 usage）。
    正确做法是按调用行取身份键 `(call_id, request_sha256_12, started_at[:19])` 做并集，本轮尺子为 `SCRATCH/c4_cost_union.py`。
14. **P09（`pilot_norm_fu003.py`）判据面与渲染面五项**：
    1. **报告层按键硬索引，产生方键面更窄 → 整阶段崩溃（本轮已修，非放宽判据）**：
       P02A 的 `na()`（`:1808-1810`）与 P02B 的 `na()`（`:2758-2759`）只写 `gate/old_shape_fires/verdict`，
       而 `write_p02_report()` 的 §7 表用 `x['clean_shape_fires']`／`x['mutation']` 硬索引（原 `:3327`）→
       任一闸门落成 `NOT_EXERCISABLE` 就 `KeyError: 'clean_shape_fires'`，`--stage p02` rc=1 且**报告根本不落盘**
       （三篇同现）。修法是渲染层把 `NOT_EXERCISABLE` 行照实渲染成三列 `NOT_EXERCISABLE` 并汇总点名条数
       （改后 `:3324-3338`，sha16 `aa743155081a9995`）——**既不算通过也不算落红**，没有把红改绿。
    2. **渲染器合同仍然敞开**：同类硬索引站点还剩 `:4908`（`write_p03_report`）、`:5705`（`build_final_html_v2`）、
       `:6670`（`write_final_report_v2`）。它们今天不崩只是因为各自产生方
       （`record()/na()` `:3768/:3774`、`check()` `:5943/:5946`）总写这两个键；
       任何新增的"无变异样本"行只要漏一个键就会再次整篇报告崩溃。根治：自测行改成带默认值的数据类
       （或 `TypedDict`＋构造器强制），而不是逐个渲染点加 `.get()`。
    3. **`RELATION_INPUT_NOT_CONSERVED` 的键粒度错了**（见 §5.1 红因拆分）：闸门按 `"A|" + relation_id` 判重，
       而严格层 `relation_id` 是 **chunk/profile 内**局部序号（FU001 58 行 52 个不同 id，DOC009 53 行 47 个，
       重复项 FU001 `REL0001×3／REL0002…0005×2`、DOC009 `REL0001…0003×3`，与 `n_duplicated` 5／3 项一致）。
       取证面是各工作区的 `_work/p031_stage/relations.jsonl`（严格层本体），该面 `row_uid = DOC|profile|chunk|ID`
       **100% 唯一**（FU003 42/42、FU001 58/58、DOC009 53/53）。
       **读数警告**：`normalized/raw_relations.jsonl` 是 P09 自己的中间面，列只有
       `raw_id/seq/face/predicate/endpoints/anchors/…`，**没有 `row_uid` 字段**——在这一面上算 `row_uid` 唯一性会得到
       "全部为空值 → 不唯一"的假红（本轮实际踩到一次）。复算必须先认文件再认字段。
       修复方向：**守恒键换 `row_uid`，`relation_id` 只作展示**；
       换键后 FU001/DOC009 的 `n_duplicated` 应归 0，FU003 的绿也从"恰好唯一"变成"按定义唯一"。
       本轮不改键，因为改键会同时改 `raw_relations.jsonl`／`canonical_relations.jsonl` 的身份面（内容面变化），
       超出"局部问题不再开专项"的边界。
    4. **落红必须有逐条明细（两处丢信息，都不是判据本身）**：
       - **序列化丢**：`STATUS_OUT_OF_DOMAIN_FINAL` 的清单产生方早就算好了（`gate_status_domain_final()` `:5885-5901` 逐条返回
         `{kind,id,value}`），但它只进 `red` 字典（`:6258-6270`）、没进 `gate_detail`（`:6271-6277`），
         于是出口件 `final_knowledge_v2.json` 里只剩闸门名数组 `gates`——盘上看不到是哪 4 条事实
         （`NRMF-0001…0004`，`merge_status = MERGED_SAME_FACT`），本批只能靠外部脚本回盘定位。
       - **写手截断**：报告里的"落红明细"行是 `json.dumps(gate_detail)[:600]`（`:4900`、`:6665`），
         `FINAL_NORMALIZATION_REPORT.md` 因此只写得出 ruler 前 6 行，**已算好的完整 14 行对账面在报告里读不到**，
         唯一完整面是 `normalized/final_knowledge_v2.json` 的 `gate_detail`。
       工程化要求：**每个落红闸门都必须把 id 清单原样落进 `gate_detail`，报告层不得用定长切片截断证据**
       （要截就分页/加"共 N 条、已截"提示）；且域表 `STATUS_DOMAIN_FINAL` 要与产生方词表（P02A 的 `MERGED_SAME_FACT` 等）
       做同步检查，而不是靠人工比对——**同步的方向（扩域表 / 禁该状态）需 PI 或专家裁定，不默认放宽**。
    5. **统一索引页跨批混面**：`output_s029/EXPERT_REVIEW_INDEX.html`（4,589 B，16:22:05，sha16 `da0056642ea2000e`）
       含三篇，但它的 FU003 行 `href` 是 `../output_s029_FU003/final_review.html`
       （09:30，222,120 B，sha16 `afe6b8c3c09f357b`）——**那是更早的 FU003 工作区，不是 TASK-C1 的
       `output_s031_FU003`**；`output_s031/EXPERT_REVIEW_INDEX.html`（3,554 B，16:21:44，sha16 `0e6d2b5986dffa5a`）
       只有 FU003 一行。所以"三篇一个入口"目前**不成立**：要么按工作区各看各的索引页，要么工程化时把索引页
       改成显式带 `workspace` 列并只收当批工作区（本轮未改，因入口的索引页写入范围属 §7 第 0 条的同族假设）。
