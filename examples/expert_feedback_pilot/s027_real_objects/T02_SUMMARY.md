# P5-S02.7 T02：科学对象登记表与样品身份上下文（源头侧修复）

- 版本 `p5_s027_t02-v1`；生成 2026-12-08T09:04:09.702196+00:00；wall 2.7 s；LLM 调用 0 次
- 输入只读：`entities` 基线三件 sha 未变（控制项 T02-G）；输出仅 `D:\Catalyst-Knowledge-Expert-Kit-P5-S02\examples\expert_feedback_pilot\s027_real_objects/`
- 正文↔SI 只作身份追溯证据，不作抽取对象：{'FU003': 'FU003-SI1', 'FU001-SI1': 'FU001'}

## 1. 登记表规模

- 科学对象条目 123 条，其中可作为实验样品绑定的 51 条；表征/测量技术对象 24 条
- 对象类别分布：{'MEASUREMENT_EVENT': 22, 'REAGENT_OR_PRECURSOR': 2, 'VERBOSE_LABEL_PHRASE': 4, 'PROCESS_STEP': 2, 'SAMPLE_FAMILY': 30, 'CONCRETE_SAMPLE': 21, 'SERIES_TEMPLATE': 1, 'COMPOSITION_RATIO': 7, 'ATMOSPHERE_OR_CARRIER_GAS': 5, 'MEASUREMENT_TARGET': 24, 'COMPONENT_OR_PROMOTER': 3, 'GENERIC_STATE_LABEL': 1, 'OXIDATION_STATE_PAIR': 1}
- 每条样品的七个 PI §二 维度都已落成带原文引文的字段：材料族/别名书写、制备路线、组成与负载、样品状态、实验组/对照组线索、反应条件、表征与测量对象、跨原文单元出现位置

## 2. 158 条科学事实的五类归因（PI §二 口径）

| 类别 | 定义 | 条数 |
|---|---|---|
| CAT1 | 原文明确报告且可以建立关联（承载该事实的原文单元里就有样品身份） | 17 |
| CAT2 | 需要跨原文单元寻找关联证据（本单元无名，登记表给出唯一可达身份） | 0 |
| CAT3 | 存在多个候选对象需上下文消歧 | 68 |
| CAT4 | 原文没有报告关联对象（全篇定位不到唯一样品） | 10 |
| CAT5 | 该事实本身不适用具体样品关联 | 1 |

逐篇分布：DOC009 {'CAT3': 28, 'CAT4': 2, 'CAT1': 12}；FU003 {'CAT3': 39, 'CAT5': 1, 'CAT1': 5, 'CAT4': 6}；FU001-SI1 {'CAT4': 2, 'CAT3': 1}

### 基线归因 → 本轮类别迁移

| 基线状态 | 本轮类别 | 条数 |
|---|---|---|
| ANCHORED | CAT3 | 28 |
| NOT_ANCHORED:AMBIGUOUS_MULTIPLE_SAMPLES_IN_CITED_EVIDENCE | CAT3 | 22 |
| ANCHORED | CAT1 | 13 |
| NOT_ANCHORED:AMBIGUOUS_SAMPLE_IN_SENTENCE | CAT3 | 11 |
| NOT_ANCHORED:NO_SAMPLE_NAME_IN_CITED_EVIDENCE | CAT4 | 10 |
| NOT_ANCHORED:NO_SAMPLE_NAME_IN_CITED_EVIDENCE | CAT3 | 7 |
| NOT_ANCHORED:NO_SAMPLE_NAME_IN_CITED_EVIDENCE | CAT1 | 4 |
| NOT_ANCHORED:AMBIGUOUS_SAMPLE_IN_SENTENCE | CAT5 | 1 |

## 3. 三口径关联率（分开报告，不以单一数字掩盖分母差异）

- 全部科学事实关联率：基线 0.4271（41/96） → 本轮登记表 0.1771（17/96）
- 适用样品关联事实的关联率：基线 0.4316（分母 95，已剔除第 5 类 1 条） → 本轮 0.1789
- 本轮登记数（17）低于基线锚定数（41）是口径收紧的结果，不是能力回退：基线把表征手段名（TG/DTA）、图表标题、族名与同一单元点名多支样品的情形一并算作已锚定；本轮对这类一律不给绑定，改判 CAT3（需消歧）并给出候选。「已绑定 + 候选齐备可消歧」的可达上限为 0.6211（17+42 条）
- 正确关联率（分层，不以按构造成立的判据充数）：A2 数值书写与样品名所在单元同现 12 通过 / 0 不成立（另有 5 条无数字书写可比对） = 1.0；A1 样品名在被引单元逐字在场 17/17 条——逐字级绑定按构造满足 A1，故不计为成绩；推断级（紧邻上文/小节）0 条绑定合并口径 1.0；B 道能与冻结参考集交叉的仅 3 条，其中一致 2 条、冲突或未主张 1 条；A 道与 B 道同时成立 2 条（另有 14 条 B 道不可观测，占位而非判错，需 T07 真实抽取后扩参考集对接）
- 关联强度拆分：逐字证据级 17 条、推断级（紧邻上文/小节）0 条、多候选可消歧但未绑定 42 条
- A2 不成立的绑定 0 条，其中推断级 0 条，逐条留证于 correctness_checks.jsonl：。这类属 T05 输入侧修正项，与样品归属是否正确是两件事。

## 4. 通道载荷规模与真实请求接线

- 分块预览 12 个；单块载荷 4364–23401 字符，上限 12 个样品/块、每样品 2 段引文
- 因条数上限被截断的分块 0 个，合计被截断对象 0 个（计入 stats，不静默丢）
- 接线位置：`pilot_llm_workflow.attach_sample_identity_channel` → 报文键 `sample_identity_context_not_facts`（PI §二「将科学对象上下文传递到后续实际 LLM 抽取请求」）
- 探针（按运行器真实分块重放 `build_messages`/`measure_request`，LLM 调用 0 次）：DOC009/characterization_measurement 报文实测 25888 字符、12 个样品、块外可引证单元 16 个；FU003/characterization_measurement 报文实测 12227 字符、8 个样品、块外可引证单元 5 个；FU001-SI1/catalyst_composition_and_preparation 报文实测 17825 字符、12 个样品、块外可引证单元 5 个；阴性对照（开关关闭）报文 0 字符、键在场=False；profile_contract 分支同样携带通道=True；恢复/补抽阶段（驱动 `recover_unit_group`，传输桩 0 次付费调用）报文 25888 字符、寄存器逐字节一致=True、通过=True；三篇全部携带=True；探针备注 FU003:mechanism_argument_and_evidence:SKIPPED_UNDECLARED_TYPES['Assertion']

## 5. 判据与自校验

- 控制项 37 通过 / 1 失败 / 0 未验证；失败明细 [{'id': 'T02-C3', 'status': 'FAIL', 'detail': 'SI 表 HDO 选择性事实归为 MISSING via -'}]；未验证明细 []
- 三条硬规矩：无逐字证据不得绑定（T02-D1/D2）；多候选或无候选一律 NOT_BOUND（T02-D3）；推断级证据标 WEAK 不与逐字同权重（T02-C5）

## 6. 结论边界

- 本轮数字是「按原文证据可达的关联」与「已有关联的可校验正确率」，不是人工专家确认的关联正确率；
- 关联率的真实提升只能在下一轮真实 LLM 抽取里复验：登记表进 Prompt 后，T01 归因工件（U12c出口 视图 177 条）里主因判为 B07 样品关联缺失的 47 条、把 B07 计入阻塞桶的 66 条 应当显著下降。本轮未执行（进程环境无 LLM_API_KEY/LLM_API_BASE）。
- 本工具不改抽取数据、不改参考集、不改 `pilot_fact_revalidation.py` 的冻结口径 `s027-v1`，不触碰 P4/S01/历史 Run 与框架目录。