# P3 命中与关系路由设计

版本：0.1.0-candidate  
状态：GPT 设计稿，待 P4/P6 样例成本与质量评估  
Schema 基线：`catalysis_expert_feedback_schema_v0_4.yaml`  
运行时基线：`normalized/domain_registry_runtime_v0_4.yaml`  
范围：第一阶段单篇文献结构化；不修改生产 extractor、prompt loader 或 pipeline。

## 1. 目标和输入输出

输入为带 Document IR 锚点的正文段落、表格结构、图注、图 panel/区域以及可用的补充信息。路由器输出一组“命中 + 选中 profile + 按需加载材料 + 待抽取局部”的任务；抽取器输出论文实例、关系、来源锚点和验证状态。注册表定义只指导识别和模板选择，不能直接复制成论文事实。

核心执行契约：

```text
源片段及锚点
  -> typed registry 精确/别名匹配
  -> 仅在歧义时找同类候选
  -> 按命中实体、关系和模态选择一个或多个 profile
  -> 从局部上下文检索子实体、表格/图像/条件/样品/证据
  -> 只加载命中的词条、作用域字段、关系模板和模态特征模板
  -> 抽取实例和来源关系
  -> 校验端点、类型、原始值、出处和映射状态
  -> 有证据则保存；歧义/无匹配/缺上下文则保留候选并显式停止或转审
```

## 2. 命中分类与匹配顺序

每个命中记录至少包含 `surface_form`、`source_anchor`、`mention_context`、`candidate_refs`、`match_method`、`mapping_status` 和置信度。按以下优先级解析：

1. **带命名空间的精确 ID**：必须同时满足 registry family 和局部作用域；裸 ID 不全局解析。
2. **专家标准名或显式别名精确匹配**：保留论文写法，并链接 registry version/term ID。
3. **Unicode/标点/大小写/常见拼写规范化**：仅做无损检索归一，输出仍保留原文。
4. **上下文消歧**：结合段落、图注、表头、样品、仪器、实验和相邻单位，比较 typed 候选；不能仅凭标签相同选一个。
5. **同类候选召回**：只在歧义或低置信时扩展同类别/父子邻域，默认 0 跳，最多 1 跳；候选只供判断，绝不是文献事实。
6. **开放词汇回退**：没有可靠命中时创建 `UNMAPPED_CANDIDATE`，允许模型提出临时标准化标签/实体类型，同时保留原名、上下文、字段、关系和锚点；不自动晋升。

命中等级是解释性状态，不得伪装成概率校准：`EXACT_ID`、`EXACT_LABEL`、`ALIAS`、`NORMALIZED`、`AMBIGUOUS`、`UNMAPPED_CANDIDATE`。只把最后四种的必要诊断信息传给下游。

## 3. profile 路由矩阵

| 触发命中 | 选择的 profile | 必须检查的局部关联 | 按需加载 |
|---|---|---|---|
| 催化剂/组分/元素/载体/助剂/制备词 | `catalyst_composition_and_preparation` | 同句/邻近表格的组分角色、负载量、样品 ID、载体、制备步骤/条件 | 命中术语、直接父类、当前 entry type 字段、关系模板 |
| 表征技术/表征指标/性质词 | `characterization_measurement` | 技术定义、scoped metric、样品、前处理、仪器/条件、值、图表/文本证据 | 命中技术的 metrics、一个 technique feature template、样品和锚点规则 |
| 峰/带/边/离子/碎片/衍射反射/热事件/吸附点/图像区域 | `characterization_measurement` + 模态 feature profile | 局部坐标、信号、赋值、作者解释、测量上下文、trace/container | 只加载命中的 modality profile；不默认加载所有专家词条 |
| 反应/性能指标/数值/选择性/收率等 | `reaction_performance_measurement_chain` | 层级表头、行/列上下文、脚注、样品、条件、时间点、单位和测试定义 | 命中性能节点路径及其所需字段模板 |
| 机理术语/因果词/支持或反驳用语 | `mechanism_argument_and_evidence` | 观察和主张是否分句表达、证据极性、限定/替代解释/负结果/争议 | 命中机制词条及 Observation/Evidence/Claim/Hypothesis 结构 |
| 两个实例之间出现专家关系/关系限定项 | 使用相应实体 profile + crosswalk | 关系两端、原始方向、qualifiers、出处、文中是否明确表达 | 一条来源关系、映射契约和必要的关系局部邻域 |

多个 profile 可由同一片段触发；对共享模板按文档去重。不能因为一个 profile 命中而注入整个 registry。

## 4. 按关系邻域找子实体

邻域检索按有类型的关系边行走，而非把命中词扩写成自由摘要：

- **技术命中** → 技术 `HAS_METRIC` 子项 → 论文报告的 `CharacterizationProcess` → `CatalystSample`、条件、`Measurement`/`CharacterizationFeature` → figure/table/text anchors → `Evidence` → 若作者解释则连接 `Claim`/`Hypothesis`。
- **技术特征命中** → `CharacterizationFeature` 的坐标和属性 → `FeatureAssignment`（仅原文赋值）→ 作者解释对象；峰/特征与解释分别锚定。
- **性能字段命中** → 注册表父子路径保留层级 → 表格标题/行列/脚注上下文 → `PerformanceTest` → 样品/条件/时间点 → 指标和 `QuantityRecord` → Evidence。不能把祖先标题、兄弟字段或注册表定义误当测量值。
- **机制词命中** → taxonomy 父子节点仅供术语解释 → 论文 mention/Observation → Evidence → 作者 Claim/Hypothesis → 支持、反驳、限定、冲突、替代解释或开放问题（有来源才生成）。
- **组成/制备命中** → 同一催化剂样品的活性组分/元素/载体/助剂 → 含量/角色/来源 → preparation process 及其步骤/参数 → 样品实例。相同名称但不同 namespace/scope 不全局合并。

每次邻域展开都记录 `parent_hit_id`、`relation_ref`、`hop`、`retrieval_reason` 和是否实际在来源中命中。只有“来源命中”的节点才能成为 document instance；注册表扩展节点只保留为候选上下文。

## 5. 表征模态的二次路由

命中 technique 后先确定来源 artifact 类型，再选该 technique 所属 template group；如果论文提取了局部特征，再叠加具体 feature profile。

| 模态 | 局部实体/属性 | 整体容器 | 关键消歧与约束 |
|---|---|---|---|
| 光谱（FTIR/DRIFTS/Raman/UV-Vis/XPS/XAS/EPR/Mössbauer/NMR 等） | PEAK/BAND/EDGE；波数、波长、结合能、能量、g 值、超精细参数、化学位移；峰宽/面积/强度及归属 | `SpectrumTrace` | 轴方向、校准、样品与采集条件按来源记录；NMR shift/assignment 为专门字段而非通用要求 |
| 质谱 | ION/FRAGMENT/ISOTOPE_PATTERN；m/z、电荷态、离子模式、加合物、同位素模式、中性丢失和碎片归属 | `SpectrumTrace(MASS_SPECTRUM)`，联用时可有色谱 trace | 结合样品/产物流、实验和图注区分催化剂表征与产物分析；GC-MS/LC-MS 不自动当成 characterization_technique 注册项 |
| 衍射/晶格 | DIFFRACTION_REFLECTION；2θ、d-spacing、倒易间距、散射矢量、hkl、物相 | `SpectrumTrace(DIFFRACTION_PATTERN)` 或带坐标的图像特征 | 波长/仪器辐射条件可选，禁止无上下文坐标转换；区分 XRD 峰和显微晶格条纹 |
| TPD/TPR/TGA/DSC | THERMAL_EVENT/PEAK/CURVE_POINT；温度、脱附/还原信号、消耗/吸附量、峰面积、升温速率、探针气 | `SpectrumTrace(TEMPERATURE_PROGRAMMED_PROFILE)` | 峰面积、峰温、耗氢/脱附量分别建量值，不能用一个峰标签代替 |
| 吸附/孔结构/粒径 | ADSORPTION_POINT/CURVE_POINT；P/P0、吸附量、孔径、表面积、孔体积、分支、模型 | `SpectrumTrace(ADSORPTION_ISOTHERM|PARTICLE_SIZE_DISTRIBUTION)` | 保存吸附/脱附支路、吸附质、脱气和计算模型；分布峰与整体曲线区分 |
| 显微/元素映射 | IMAGE_FEATURE/ELEMENT_MAP；ROI、颗粒尺寸、尺度条、像素位置、元素分数/空间分布 | `SpectrumTrace(MICROSCOPY_IMAGE_OR_MAP)` 或 figure panel | 图像区域和尺度是关键上下文；无谱轴时也可以是 trace container；EDS/EELS 局部谱仍可用谱特征 |
| 元素/体相分析 | 有来源的元素/含量/负载/杂质/毒物量值 | 表格/报告容器 | 保留消解、校准、检测限、单位基准；结果不是图谱峰记录 |
| 机械/滴定等 | 来源报告的强度/损失率/滴定量或曲线特征 | 表格、曲线或文本锚点 | 不强塞进谱图峰字段，保留方法专属单位和条件 |

整曲线 `SpectrumTrace` 与可解析的 `CharacterizationFeature` 是一对多；曲线数字化点的 `point_origin=DIGITIZED_FROM_FIGURE`，不能冒充作者表格报告值。图像没有明确曲线轴时，保留 artifact 和 ROI，不虚造坐标。

## 6. 抽取上下文与效率

每个路由任务上下文由四部分组成：

1. 当前源片段及最小可用锚点（正文窗口、图注/panel、表格层级表头/行/列/脚注）。
2. 实际命中的注册表定义、显式别名、直接父类；子项只加载命中 profile 明确依赖的字段/关系。
3. 一个技术/模态模板、一个实体 profile，以及当前命中涉及的 predicate crosswalk 子集。
4. 通过局部源搜索命中的样品、条件、数量、解释和支持/争议片段；没有命中的上下文标 `NOT_REPORTED` 或 `UNRESOLVED`，不能让模型补齐。

效率策略：先本地索引召回术语/锚点，再对歧义进行模型消歧，然后按 profile 批量抽取；每文档共享 template 去重。记录每次加载的 term IDs、关系模板、上下文字符/token 数、调用数、召回候选数、最终来源命中数、未解析数和重复候选数。首轮不要求预先制作金标准；阈值在专家检查反馈和后续评估集积累后再决定，不在 P3 臆设。

## 7. 失败、歧义和停止规则

- 两个或以上候选在当前证据下不可区分：`AMBIGUOUS` + 候选列表 + 缺失消歧线索；只抽取不依赖该选择的其余信息。
- 词表无命中：正常创建带原始 surface form 的 `UNMAPPED_CANDIDATE`，继续抽取来源明确的类型、属性、关系和证据；不映射到“最相似专家词”。
- 关系端点未出现在正文实例：保留 typed unresolved target 或 relation candidate；不能生成规范事实边。
- 来源有实体但未报告数值/归属/单位：标 `NOT_REPORTED`，不根据技术常识填值。
- 只有图像且不可读/无法标轴：保留 figure/panel/ROI 与人工可读文本，不推断峰位；数字化失败显式记录。
- 校验失败：记录错误列表和部分有效记录；保留原始候选，不静默丢弃；错误按字段局部隔离，不阻塞无关 profile。
- 来源重复展示同一个结果：合并为一个语义记录、多锚点；样品、条件、时间点不同则不合并。

## 8. 路由过程伪代码

```python
for source_unit in document_ir.units:
    mentions = detect_terms_features_and_relations(source_unit)
    hits = resolve_typed(mentions, exact_id=True, aliases=True, context=True)
    for hit in hits:
        if hit.ambiguous:
            hit.candidates = expand_same_class(hit, max_hops=1)
        profiles = select_profiles(hit, source_unit.modality, source_unit.context)
        bundle = load_minimal_bundle(hit, profiles, deduplicate_per_document=True)
        evidence_context = retrieve_local_neighbors(source_unit, hit, profiles)
        records = extract_source_grounded_instances(bundle, evidence_context)
        validation = validate_candidate_contract(records)
        persist_candidate_records_and_errors(records, validation, provenance=True)
```

该设计定义 P3 路由边界和数据契约，不表示伪代码已经连接到生产代码。P4/P6 继续用真实样本检验模态字段完整性、抽取质量和成本；P7/P8 再评估实现与迁移。
