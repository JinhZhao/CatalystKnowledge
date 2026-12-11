# Changelog

本文件记录对外发布的版本变更。格式参考 Keep a Changelog，版本号遵循 SemVer。

## 1.0.0 — 2026-12-11

定位变更：仓库从 **Catalyst Knowledge Expert Kit**（14 段 DAG 框架 + 专家可改配置）转为
**Catalysis Literature Structuring Pipeline**（单篇文献结构化统一入口为主发布面）。

### 新增

- `examples/expert_feedback_pilot/tools/pilot_single_doc_workflow.py`：单篇文献统一入口，十阶段
  `P01 → P02 → P03 → P04 → P07 → P08 → P09 → P10 → P05 → P06`；每篇独立工作区、逐阶段落盘台账、
  付费阶段（P02/P04/P05/P07）需 `--allow-llm` 且先过同栈认证探活。
- 阶段驱动脚本 30 个（`examples/expert_feedback_pilot/tools/`）：预处理与路由、结构化抽取与自动恢复、
  实体规范化与知识融合、七类科研认知、全文知识档案（K01–K12）、最终档案合并、规范化档案 v2、
  开放关系准入、科学问题卡、统一档案与审查 HTML。
- 专家知识资产：`proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml`（Schema 0.4.1）、
  `docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml`（Runtime 0.4.0）、
  `docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl`（词条 v0.2）、
  `docs/expert_feedback/normalized/expert_adjudications_v0_2.jsonl`（专家裁定）、
  `docs/expert_feedback/P3_ROUTING_DESIGN.md`（路由设计）。
- P05 冻结规程资产：`examples/expert_feedback_pilot/output_s027/sq_three_docs/SQ_TEMPLATE.json`、
  `SQ_EXTRACTION_SKILL.md`（发布边界内的显式例外，见 `.gitignore` 注释）。
- P10 参考事实底块：`examples/expert_feedback_pilot/s027_real_objects/`（9 件）。
- 离线测试台：`examples/expert_feedback_pilot/tests/` 14 个模块。
- `examples/expert_feedback_pilot/SINGLE_DOCUMENT_WORKFLOW.md`：交接文档（阶段地图、输入契约、
  三篇批次实测状态、已知缺陷与取证口径）。

### 变更

- `README.md` 全量重写为新定位；`requirements.txt` 补齐 `httpx`、`PyMuPDF`、`python-docx`、`openpyxl`
  四项此前未声明但闭包实际使用的依赖。
- `CONTRIBUTING.md`、`docs/LOCAL_TESTING_GUIDE.md` 中的克隆地址改指实际仓库
  `JinhZhao/CatalystKnowledge`。
- `.gitignore` 增加发布边界规则：工作区产物 `output/`、`output_*/`、`_work/`、`input/`、`*.zip`、`*.docx`
  不入库。

### 安全

- 移除 `scripts/phase3_extraction_patch.py`、`scripts/phase3_f02_e2e_execution.py`、
  `scripts/phase3_repair_rerun.py` 中硬编码的 LLM API Key，
  改为缺失 `LLM_API_KEY` 时立即 `SystemExit` 并提示从环境变量注入。全仓复扫该密钥形态命中 0。
- **注意**：该密钥曾随 v0.1.0 进入公开历史提交，仅从当前树移除不等于撤销泄露；轮换须由凭据所有方处理。

### 已知限制（发布时如实记录，未宣称未实现的功能）

- 原始论文 PDF/ZIP 不入库；按 `reports/test_set_manifest.json` 自备输入，缺失时阶段记 `SOURCE_MISSING`。
- 审查 HTML 与运行产物不入库，README 只描述其形状与字段。
- pilot 层不变量测试 2 条红（锚点唯一写手、锚点索引白名单），属既有不变量撞新增脚本，未删测试、
  未降断言、未改期望值消红。
- 严格层关系 `relation_id` 是 chunk/profile 内局部序号，运行内唯一键为 `row_uid`。
- 引用原文逐字覆盖率（三篇实测）11.0% / 29.4% / 9.0%，未达"逐字证据"目标。

## 0.1.0 — 2026-11-07

首个工程基线：14 段 DAG Pipeline、F02 端到端示例、VLM 图像理解 141 条记录、交互式 HTML 报告。
该版本的完整内容保留在分支 `archive/pre-pipeline-v0.1.0` 与标签 `v0.1.0`。
