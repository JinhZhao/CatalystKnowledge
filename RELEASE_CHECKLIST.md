# RELEASE_CHECKLIST — Catalysis Literature Structuring Pipeline v1.0.0

发布日期：2026-12-11 ｜ 阶段：任务书阶段四（发布前检查）
发布分支所在工作树：`Catalyst-Knowledge-Expert-Kit` 的 `P5-S02` 工作树（四个工作树共享同一 Git 对象库，发布动作写的是共享对象库，不改各工作树检出）
候选分支：`release/literature-pipeline-v1`（基线 `2a26dfa86bf0ce155a8b5537e047869e264e9ddc`）
历史保护：`origin/archive/pre-pipeline-v0.1.0` = `2a26dfa86bf0ce155a8b5537e047869e264e9ddc`；标签 `v0.1.0` → 提交 `9150c669f9d202377dbba20180dff018b0a9ba2a`（两者均已确认在远程）

> 本清单每一条都给**可重算的判据**（盘上工件 / 命令 / 文件:行号），不是自述。
> 仿真台 `SCRATCH/clone_sim` = 对本候选分支的提交树（`git write-tree`，其 SHA 记于发布交付报告，不写在本件里——本件自身属于那棵树，写死即自指失真）
> 做 `git archive | tar -x` 解出的干净树，发布面 **336 件**；跑过测试后该目录会多出 `__pycache__` 与探针产物，故计数一律以 `git ls-tree -r --name-only` 为准。
>
> 记号 `SCRATCH/` = 本窗取证用的一次性本地脚本与仿真目录（**未纳入发布包**，仓库里读不到这些路径）。
> 凡本文引用它们作证据处，读数本身已写进正文与表格，可按正文口径在盘上工件独立复算。

## 0. 结论

**发布前检查通过，无停止条件触发。** 阻断项两类均已由 PI 裁定处置（硬编码密钥=移除；机构网关=原样发布）。
带 2 条已知不变量红灯发布（PI 裁定），并在 README《已知限制》与本件同时披露。

## 1. 七项检查逐条结论

| # | 检查项 | 结论 | 判据 |
|---|---|---|---|
| 1 | 入口能否定位 | PASS | `examples/expert_feedback_pilot/tools/pilot_single_doc_workflow.py`；干净树内 `python -X utf8 tools/pilot_single_doc_workflow.py --help` → rc=0（stdout 2,141 字符）；`--stage index` 正常返回 JSON |
| 2 | 配置与专家资产是否完整 | PASS | 自足性探针 20/20 项 OK：`pilot_config.yaml` 声明的 `schema/runtime_registry/registry_terms/route_design/manifest` 五条输入路径全部解析到发布面内；词条库 1,291 行、裁定集 57 行、runtime 注册表 10 顶层键、Schema v0.4 20 键、契约 16 键、`s027_real_objects` 9/9 件、SQ 冻结模板 2 件；31 个 `tools/*.py` 全部 `py_compile` 通过。<br>README 宣称的"1278 indexed terms"已按**加载器自己的谓词**在发布树上重算确认（非抄录历史数字）：`tools/pilot_workflow.py:661-669` 的 `registry_family ∈ PROFILE_BY_FAMILY` 过滤保留 1,291 行中的 1,278 行，被滤掉的 13 行属 `catalyst_type_group`(7) 与 `support_group`(6) 两族，`term_id` 在保留集内无重复 |
| 3 | 依赖是否明确 | PASS（已补齐） | `requirements.txt` `+9 −3`：补声明 `httpx / PyMuPDF / python-docx / openpyxl`（此前缺失，新环境按旧文件装完跑不起来）；本机 Python 3.11.9 对入口闭包所需模块全部可 import |
| 4 | 运行命令是否可复现 | PASS | README §运行 中**离线可执行的 4 条**在干净树逐条执行（`SCRATCH/clone_sim6`，未跑过测试的原始解出）：`--stage index` rc=0；`--stage P01 --dry-run` rc=0（`PASS {"files":2,"documents_parsed":0,"source_missing":[]}`，见 §5 第 2 条）；`--stage P02 --dry-run` **rc=1**（`[P02] FAILED` → `stopped_at: P02`）；`--stage P08,P06` **rc=1**（`[P08] BLOCKED`、`[P06] PASS` 全零产出，见 §5 第 4 条）。台账 `cost.llm_calls = 0` 全程成立 → **无凭据也能复现且不会偷偷付费**。两个非零退出码是"缺输入即响亮失败"的**期望行为**，不是发布缺陷；付费命令（`--stage all --allow-llm`、`--reuse …`）本轮不执行（任务书禁止额外大规模 LLM 测试） |
| 5 | 基础测试是否通过 | 双面读数（见 §2） | 无凭据、无输入时链路**响亮记红**而非静默绿：`P02 → FAILED`、`P04/P05/P08 → BLOCKED`（自带 `unmet` 前置清单） |
| 6 | `git diff` 是否含无关文件 | PASS | 暂存集与派生白名单逐条相等：`whitelist=82 staged=82 missing=[] extra=[]`；改动面（按仓库自身 `core.autocrlf=true` 配置度量）见 §3 |
| 7 | 是否存在 API Key／密码／个人路径／私有文献数据 | 见 §4 | 密钥形状全零；私有文献 0 件入库；个人绝对路径仅剩 v0.1.0 既有 1 处（已披露，不越权改 `scripts/**`） |

## 2. 基础测试双面读数（阶段四第 5 项）

必须分面报：**"就地跑"与"干净克隆能跑"是两回事**。运行产物按 PI 裁定完全不入库，直接决定后一面。

| 台面 | 就地（S02 工作树，产物在场） | 干净克隆（发布面，产物不入库） |
|---|---|---|
| pilot 层 `examples/expert_feedback_pilot/tests` | 381 passed / **2 failed** / 162 subtests | 361 passed / **7 failed** / 14 errors / 1 skipped / 162 subtests |
| 框架层 `tests/` | 本窗未执行（不动受保护产物） | 134 passed / **4 failed** |

干净克隆一列是**在最终提交树上重测**的：`git archive <最终 write-tree> | tar -x` 解到 `SCRATCH/clone_sim5`（336 件）后再跑，
本文其余读数（§1 自足性 20/20、§4 扫描、§3 件数）均指向同一棵树。**耗时有意不报**：同一棵树两次复跑在 26–69 s 间浮动，
取决于机器负载，墙钟时间不作判据（README 同口径）。

归因（逐条落证据，不用"环境差异"含糊过去）：

1. **pilot 层两面差的 20 项 = 全部是被排除的运行产物**，不是代码缺失。取同一批 3 个测试文件在两面各跑一次对照：
   就地 `2 failed / 144 passed / 16 subtests` vs 干净克隆 `7 failed / 125 passed / 14 errors`，差值 `19` 与"passed 减少 19"严格吻合，
   且逐条异常均为 `FileNotFoundError`，指向 `output/`、`output_s025/`、`output_s026_u10b/` 下的历史 LLM run 与台账
   （例：`output_s026_u10b/llm_extractions/llm_run_20261206T002338Z/DOC009/characterization_measurement/chunk_001.json`、
   `output_s025/preprocessing_manifest.json`）；另有 1 项 `tests/test_p5_s027_entity_class_table.py:45` 在产物缺失时**自行 SKIP**（行为正确）。
2. **pilot 层两面共有的 2 红 = 既有不变量测试**（`test_p5_s026_u9a_anchor_normalization.py:148` 唯一写手断言、`:352` 锚点索引白名单断言），
   按 PI 裁定带红发布；**未删测试、未降断言、未改期望值消红**。定性（改代码走共享规则 vs 把校验类例外登记进白名单）仍待 PI 拍。
3. **框架层 4 红与本次发布无关**：把 `2a26dfa`（v0.1.0）另解到 `SCRATCH/v010_sim` 跑同一命令，得 `134 passed / 4 failed`，
   失败节点 ID 与发布面完全一致（`test_phase2_adapters.py::TestDocumentIRAdapter::test_create_adapter`、
   `::TestDAGIntegrity::test_dry_run`、`test_phase2_f02_integration.py::TestRound1DryRun::test_real_dag_validates_clean`、
   `::TestRound3RealAdapterExecution::test_pipeline_partial_run_document_ir_to_extraction`）→ 属 v0.1.0 既有红灯。

## 3. 发布面构成与改动纯度（第 6 项）

- 发布面 **336 件** = v0.1.0 已跟踪 263 件 + 本次新增 73 件；本次提交触及 **82 件**（新增 73 + 修改 9），逐件 SHA256 见 `RELEASE_FILE_MANIFEST.md`（该清单覆盖 80 件运行内容，两件发布文档不给自己算哈希）。
- 体量口径同上，**按 80 件运行内容报数**（含本件在内就会随每次编辑失效，属自指失真）：工作区字节 **6,252,326 B**、暂存 blob **6,234,344 B（5.95 MB）**，差 17,982 B 全部来自 `core.autocrlf=true` 的行尾归一 → 本清单与文件清单一律以 **blob 口径**报数。该口径由**合并后的 main 树逐行复算**得出；正是这次复算抓到 `RELEASE_FILE_MANIFEST.md` 的 `README.md` 行落后一次编辑（+159 B），已在该件订正。
- 暂存方式：`.gitignore` 挡不住 218 MB 运行产物，故采用**白名单式显式 `git add`**，再与白名单逐条比对（`missing/extra` 均空）；
  被忽略规则误挡的必需冻结件用 `git add -f` 显式纳入并复验。
- 改动面（真实读数，非 `core.autocrlf=false` 下的假性整文件改动）：
  `.gitignore +13/−0`、`README.md +272/−315`、`requirements.txt +9/−3`、`CONTRIBUTING.md +1/−1`、
  `docs/LOCAL_TESTING_GUIDE.md +1/−1`、`proposed_schemas/evidence_context_schema_v1.yaml +23/−24`、
  `scripts/phase3_{extraction_patch,f02_e2e_execution,repair_rerun}.py 各 +2/−1`、`RELEASE_CHECKLIST.md`、`RELEASE_FILE_MANIFEST.md`。
- **两处非本窗产生的改动被带上，逐条说明归属（不静默吸收）**：
  1. `scripts/phase3_*.py` 各 1 行：删除硬编码密钥字面量，改为 `raise SystemExit(...)` —— PI 裁定①的直接落实，不是框架功能改动。
  2. `proposed_schemas/evidence_context_schema_v1.yaml`：该改动产生于其他批次，本窗核实后判定**必须带走**——
     v0.1.0 版在 `compatibility_mapping:` 下写了裸的 `A -> B (C)` 行（未加 `#`、未成列表），
     `yaml.safe_load` 直接 `ParserError`（约第 212 行处报 `expected <block end>, but found '<scalar>'`），
     而 `docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml:32` 的 `evidence_context` 路径正指向该件；
     不带就是发布一份**载入即崩的契约**。改后版把映射写成 `mappings:` 列表（解析得 12 个顶层键），
     并新增 `UNASSESSED`（`evidence_strength` 由 `required: true` 改为 `required: false` + `default: UNASSESSED`，
     属"未评不得冒充已评"的收口）。发布面内**无任何 `.py` 引用 `UNASSESSED`**（全库 grep 0 命中）→ 对已发布管线行为零影响。

## 4. 密钥 / 隐私 / 私有数据面（第 7 项）

扫描对象 = 干净树 336 件实际内容。尺子六类形状，**每条都做过基线差值阳性对照**（植入探针→计数增→删探针→回基线），
证明其有判别力而非恒真/恒假过滤。

| 形状 | 命中 | 处置 |
|---|---:|---|
| `sk-[A-Za-z0-9]{16,}` | 0 | 三处硬编码 Key 已删（PI 裁定①）。⚠️ 该密钥曾随 v0.1.0 进入**公开历史提交**，从当前树移除 ≠ 撤销泄露；轮换须由凭据所有方处理 |
| `Bearer <token>` | 0 | — |
| `api_key/secret/password/passwd = "…"` | 0 | README 占位符与 `scripts/test_012*.py` 桩值经核为良性，非凭据 |
| 个人用户名 / 用户目录盘符形状 | 1 | `scripts/pipeline_004b_f02_table_recognition.py:74`，v0.1.0 既有内容且未被本次改动触及 → 只披露，不越权修改 `scripts/**`（AGENTS.md 保护区）。本表其余行一律以形状名指代，不写死字面路径 |
| 会话 UUID / Unix home 路径 | 0 | 入口脚本的会话记录默认个人目录已删（改为仅从 `P5_SESSION_TRANSCRIPT` 读，未设置时响亮失败） |
| 文档内一次性取证尺子的临时目录绝对路径 | 0 | 17 处统一改为 `SCRATCH/` 记号并在文档开头定义——这些尺子**不在发布范围内**，原样引用会让读者找不到文件 |
| 新发布内容中的绝对路径 | 12 | 全部落在**冻结知识资产**的 provenance 字段：`examples/expert_feedback_pilot/s027_real_objects/t02_manifest.json`（11）与 `T02_SUMMARY.md`（1）；除此之外新增 73 件内容中绝对路径命中为 0。按原封字节发布（改一个字节即篡改该事实宇宙的登记），后果见 §5 第 3 条 |
| 机构网关 `chemestack.dicp.ac.cn` | 15 处 / 13 件 | 其中既有内容 14 处 / 12 件，另 1 处为本件自身的披露性引用。按 PI 裁定②**原样发布、不脱敏**，含 `examples/expert_feedback_pilot/pilot_config.yaml` 的 `default_api_base` |

## 5. 已知限制（与 README《已知限制》一致，逐条标证据等级）

1. **文献输入与运行产物不入库**（PI 裁定③）。排除面按桶清点（发布 336 件 + 排除 2,477 件 = 盘上 2,813 件，除 `.git`/缓存）：

   | 排除桶 | 件数 | 体量 |
   |---|---:|---:|
   | `examples/expert_feedback_pilot/output*` 运行工作区 | 2,326 | 218.02 MB |
   | `examples/expert_feedback_pilot/input/`（10 PDF、2 DOCX、`文献 FU.zip` 24,072,710 B、4 JSON） | 17 | 50.27 MB |
   | `docs/expert_feedback/` 审计与运行面 | 104 | 7.51 MB |
   | 闭包外的 `tools/` 一次性驱动（探针/试跑/审计脚本） | 10 | 0.79 MB |
   | `reports/` 中未随发布冻结件的批次报告 | 10 | 0.25 MB |
   | `_work/` 融合暂存 | 9 | 1.08 MB |
   | `.git` 工作树指针文件（非内容） | 1 | ~0 |
   | **合计** | **2,477** | **277.92 MB** |

   **后果**：干净克隆无文献可读，§2 的 19 项 `FileNotFoundError` 与 1 项 SKIP 由此产生；管线自身可跑通"索引/台账/判据"面，但真实抽取须自备输入。
2. **无输入时 P01 的 dry-run 读数偏乐观**（实测 + 代码定位）：干净树里 `--stage P01 --dry-run` 报
   `PASS {"files": 2, "documents_parsed": 0, "source_missing": []}`，而**去掉 `--dry-run` 同一命令记 `false`**。
   根因：`tools/pilot_single_doc_workflow.py:300-345` 的 `source_status` 按"清单声明了几个文件"判在场，不按"盘上是否读得到"判 →
   dry-run 会把缺失输入显示成无缺失。**本轮不改代码**（发布任务不扩功能），使用时以非 dry-run 读数为准。
3. **冻结事实宇宙会在别的机器上判为外批**（代码口径推断，**未实测**：干净克隆缺 `output_s027` 产物，该路径不可达）：
   `tools/pilot_open_relation_admission.py:58,145-168` 按事实宇宙自己 manifest 的 `inputs.entities` 解析输入根，
   与本篇工作区不等即判 `facts_foreign_batch` 并令 `facts, checks = [], {}`。
   因 §4 所述 provenance 路径按原封字节发布，非源机克隆上该层默认贡献 0 条事实——这是防跨批污染的闸门在正常工作，**不是缺陷**，但会影响首次运行的期望产出量。
4. **P06 在零产出面上仍记 `PASS`**（实测台账 `SCRATCH/clone_sim6/…/output_s029_FU003/runs/workflow_ledger.json`：
   P06 共 9 件产物，其中 5 件数据出口 `final_entities/facts/relations/evidence/cognition.jsonl` 为 `bytes: 0, rows: 0, sha256_16: e3b0c44298fc1c14…`（空串哈希），
   另 4 件 `final_knowledge.json`(8,347 B)、`final_review.html`(12,445 B)、`final_scientific_questions.json`(268 B)、`FINAL_REPORT.md`(4,198 B) 非空——它们渲染的正是 0 实体/0 事实/0 严格关系，
   并把上游 `P02 FAILED`、`P04/P05/P08 BLOCKED` 打在页面上）。
   故**不构成数据虚报**；但"状态词与上游失败并置"的观感需使用者自觉，判据是否应把"零产出"单列一档留待后续批次裁定。
5. **严格复现的天花板未变**：三篇逐字锚点覆盖率 11.0% / 29.4% / 9.0%；`relation_id` 仍是篇内局部序号，不是全局唯一 ID。
6. **2 条不变量红灯**随发布带走（PI 裁定④），修法二选一未拍，见 §2 第 2 条。

## 6. 停止条件核查

- 发现明文密钥 → 已在当前树清除（无新增泄露源）；历史泄露的撤销属凭据所有方职责，已在 §4 与本文件显著位置记录，**未自行忽略**。
- 不确定归属的私有文件 → 未发现（文献输入按 PI 裁定③整面排除）。
- 因此**不触发停止**；进入阶段五（提交 → 推送候选分支 → 确认历史分支完整 → 判历史兼容 → 经 PR 合并 main → 打 `v1.0.0`）。
