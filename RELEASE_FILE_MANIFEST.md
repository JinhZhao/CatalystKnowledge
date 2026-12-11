# 发布文件清单（release/literature-pipeline-v1）

本清单逐件对**暂存 blob** 计算 SHA256（即真正进入提交的内容），而非工作区字节：仓库配置为 `core.autocrlf=true` 且无 `.gitattributes`，工作区行尾与 blob 可能不同。

- 件数：**80**
- 字节合计：**6,234,344 B（5.95 MB）**
- 其中新增 `71` 件、修改 `9` 件
- 清单覆盖范围：仅上述 80 件发布内容。本清单自身与 `RELEASE_CHECKLIST.md` 不在其中（不给自身算哈希）；两者的落点以发布提交的 commit SHA 为准。

## 按扩展名分布

| 扩展名 | 件数 | 字节 |
|---|---:|---:|
| `.jsonl` | 6 | 3,146,448 |
| `.py` | 49 | 2,789,679 |
| `.yaml` | 8 | 145,763 |
| `.md` | 9 | 120,136 |
| `.json` | 6 | 29,555 |
| `(none)` | 1 | 1,804 |
| `.txt` | 1 | 959 |

## 逐件清单

| # | 状态 | 字节 | SHA256（前 16） | 路径 |
|---:|:--:|---:|---|---|
| 1 | M | 1,804 | `70bf9ce87a3fc027` | `.gitignore` |
| 2 | A | 3,808 | `adda092adeb538f6` | `CHANGELOG.md` |
| 3 | M | 11,081 | `eed6d7d703fd886e` | `CONTRIBUTING.md` |
| 4 | M | 20,389 | `9d903e1ef5baf897` | `README.md` |
| 5 | M | 11,347 | `01d34f8379a99775` | `docs/LOCAL_TESTING_GUIDE.md` |
| 6 | A | 11,821 | `5d50c3b8372a370e` | `docs/expert_feedback/P3_ROUTING_DESIGN.md` |
| 7 | A | 21,147 | `6497170f6278df4a` | `docs/expert_feedback/normalized/domain_predicate_crosswalk_v0_3.yaml` |
| 8 | A | 2,442,001 | `daf38be869d759f2` | `docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl` |
| 9 | A | 22,669 | `cac382f9763a8274` | `docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml` |
| 10 | A | 96,667 | `e6d80ca836c06ed8` | `docs/expert_feedback/normalized/expert_adjudications_v0_2.jsonl` |
| 11 | A | 9,780 | `9960f44d0cae41c0` | `docs/expert_feedback/validate_p2_schema_bundle.py` |
| 12 | A | 4,234 | `8b2bf97156d103d5` | `examples/expert_feedback_pilot/README.md` |
| 13 | A | 44,917 | `4bc34ac2438f0437` | `examples/expert_feedback_pilot/SINGLE_DOCUMENT_WORKFLOW.md` |
| 14 | A | 6,249 | `a21fcbd39c10740b` | `examples/expert_feedback_pilot/output_s027/sq_three_docs/SQ_EXTRACTION_SKILL.md` |
| 15 | A | 7,892 | `38857ef33a3da1e9` | `examples/expert_feedback_pilot/output_s027/sq_three_docs/SQ_TEMPLATE.json` |
| 16 | A | 1,551 | `c6c80904ae5d3bf7` | `examples/expert_feedback_pilot/pilot_config.yaml` |
| 17 | A | 7,062 | `de8a4e90a7a60d0b` | `examples/expert_feedback_pilot/reports/test_set_manifest.json` |
| 18 | A | 6,290 | `83df78a5e2bf04d6` | `examples/expert_feedback_pilot/s027_real_objects/T02_SUMMARY.md` |
| 19 | A | 5,484 | `8739e84cfe374f23` | `examples/expert_feedback_pilot/s027_real_objects/controls_t02.json` |
| 20 | A | 36,179 | `d19e1f7e74bf264d` | `examples/expert_feedback_pilot/s027_real_objects/correctness_checks.jsonl` |
| 21 | A | 158,065 | `8eb707a76b77c63f` | `examples/expert_feedback_pilot/s027_real_objects/fact_linkage_classification.jsonl` |
| 22 | A | 2,938 | `7727ffc84fb38392` | `examples/expert_feedback_pilot/s027_real_objects/linkage_rates.json` |
| 23 | A | 3,356 | `1516f1c3dec375a0` | `examples/expert_feedback_pilot/s027_real_objects/request_wiring_probe.json` |
| 24 | A | 174,293 | `5001c055216813e0` | `examples/expert_feedback_pilot/s027_real_objects/sample_context_preview.jsonl` |
| 25 | A | 239,243 | `dd6f1028599879b9` | `examples/expert_feedback_pilot/s027_real_objects/science_object_register.jsonl` |
| 26 | A | 2,823 | `43f3f9132d10f437` | `examples/expert_feedback_pilot/s027_real_objects/t02_manifest.json` |
| 27 | A | 76,616 | `e265762624a2e3b9` | `examples/expert_feedback_pilot/tests/test_p5_auto_recovery.py` |
| 28 | A | 9,655 | `0bbd7eafe9acf192` | `examples/expert_feedback_pilot/tests/test_p5_s01_contract.py` |
| 29 | A | 46,590 | `e7d8f5c7da4cbafc` | `examples/expert_feedback_pilot/tests/test_p5_s026_u10b_knowledge_channels.py` |
| 30 | A | 27,875 | `0ba5129ee4177813` | `examples/expert_feedback_pilot/tests/test_p5_s026_u11_coverage_ruler.py` |
| 31 | A | 31,693 | `a7ae2893b536ab44` | `examples/expert_feedback_pilot/tests/test_p5_s026_u9a_anchor_normalization.py` |
| 32 | A | 3,530 | `d9676582ba851266` | `examples/expert_feedback_pilot/tests/test_p5_s027_chain_env_routing.py` |
| 33 | A | 3,094 | `8d748f9e21f04413` | `examples/expert_feedback_pilot/tests/test_p5_s027_entity_class_table.py` |
| 34 | A | 13,362 | `b09c65bf2723c3c5` | `examples/expert_feedback_pilot/tests/test_p5_s027_epistemic_channel_scope.py` |
| 35 | A | 5,553 | `d34fa095baf1069d` | `examples/expert_feedback_pilot/tests/test_p5_s027_freshness_gate.py` |
| 36 | A | 12,192 | `3d913e3859fff080` | `examples/expert_feedback_pilot/tests/test_p5_s02_knowledge_index.py` |
| 37 | A | 33,829 | `5bd501265d486327` | `examples/expert_feedback_pilot/tests/test_p5_s02_routing.py` |
| 38 | A | 35,568 | `7589c0779cce24bb` | `examples/expert_feedback_pilot/tests/test_p5_s02_task_planner.py` |
| 39 | A | 43,170 | `7cc8ddf22ddadbb5` | `examples/expert_feedback_pilot/tests/test_p5_s04_evidence_locator.py` |
| 40 | A | 5,481 | `9f1011f5101a56b0` | `examples/expert_feedback_pilot/tests/test_p5_s05_scope_and_budget.py` |
| 41 | A | 70,783 | `8d350d9fb78ec58f` | `examples/expert_feedback_pilot/tools/auto_recovery_engine.py` |
| 42 | A | 9,867 | `3be02a2fcda50734` | `examples/expert_feedback_pilot/tools/expert_knowledge_index.py` |
| 43 | A | 27,676 | `2ad1e92dd2db6365` | `examples/expert_feedback_pilot/tools/extraction_task_planner.py` |
| 44 | A | 28,468 | `7baf772319c46a62` | `examples/expert_feedback_pilot/tools/knowledge_coverage_checker.py` |
| 45 | A | 23,882 | `8b55d410f54f1892` | `examples/expert_feedback_pilot/tools/pilot_capability_inventory.py` |
| 46 | A | 47,658 | `7af96ed8995d5996` | `examples/expert_feedback_pilot/tools/pilot_document_metadata.py` |
| 47 | A | 56,346 | `4ad7c46baeb4865e` | `examples/expert_feedback_pilot/tools/pilot_entity_fusion.py` |
| 48 | A | 19,178 | `b4b98a2e45db2d94` | `examples/expert_feedback_pilot/tools/pilot_epistemic_extraction.py` |
| 49 | A | 85,339 | `96bd3d8f01fa545b` | `examples/expert_feedback_pilot/tools/pilot_epistemic_knowledge.py` |
| 50 | A | 42,322 | `8ef30a5cdcbefaae` | `examples/expert_feedback_pilot/tools/pilot_epistemic_seven_category.py` |
| 51 | A | 5,087 | `dac2ff3ea5c017ff` | `examples/expert_feedback_pilot/tools/pilot_evidence_quote_probe.py` |
| 52 | A | 188,136 | `d2122ee0a0553ddb` | `examples/expert_feedback_pilot/tools/pilot_fact_revalidation.py` |
| 53 | A | 57,223 | `fd09f868e4625bd5` | `examples/expert_feedback_pilot/tools/pilot_final_export.py` |
| 54 | A | 93,979 | `e14dae279bc14fdf` | `examples/expert_feedback_pilot/tools/pilot_final_html.py` |
| 55 | A | 7,534 | `2e6f401818c2088b` | `examples/expert_feedback_pilot/tools/pilot_final_install.py` |
| 56 | A | 57,974 | `6a2d1b0240e77b46` | `examples/expert_feedback_pilot/tools/pilot_final_tables.py` |
| 57 | A | 35,538 | `4668e44c3bb3e8bc` | `examples/expert_feedback_pilot/tools/pilot_final_workflow.py` |
| 58 | A | 117,605 | `4424828802d39908` | `examples/expert_feedback_pilot/tools/pilot_llm_workflow.py` |
| 59 | A | 399,313 | `aa743155081a9995` | `examples/expert_feedback_pilot/tools/pilot_norm_fu003.py` |
| 60 | A | 42,960 | `a695a6dceb456ef6` | `examples/expert_feedback_pilot/tools/pilot_open_relation_admission.py` |
| 61 | A | 82,049 | `8c2967c74133c1ec` | `examples/expert_feedback_pilot/tools/pilot_p033_fu003_final.py` |
| 62 | A | 151,124 | `7b7c231ea324652d` | `examples/expert_feedback_pilot/tools/pilot_p03_fu003_fulltext.py` |
| 63 | A | 55,212 | `f460699e0420fdea` | `examples/expert_feedback_pilot/tools/pilot_role_source_correction.py` |
| 64 | A | 129,346 | `06df374aef03d815` | `examples/expert_feedback_pilot/tools/pilot_science_object_context.py` |
| 65 | A | 114,285 | `a6df74ad2d488dbe` | `examples/expert_feedback_pilot/tools/pilot_single_doc_audit_html.py` |
| 66 | A | 66,421 | `a066270bc97cda74` | `examples/expert_feedback_pilot/tools/pilot_single_doc_export.py` |
| 67 | A | 145,907 | `ae70bafdfd1badfe` | `examples/expert_feedback_pilot/tools/pilot_single_doc_workflow.py` |
| 68 | A | 147,046 | `bce27e6143d8d8be` | `examples/expert_feedback_pilot/tools/pilot_sq_three_docs.py` |
| 69 | A | 61,345 | `a693c9f3b12a92c7` | `examples/expert_feedback_pilot/tools/pilot_workflow.py` |
| 70 | A | 13,888 | `fd1dd6be7a1518c7` | `examples/expert_feedback_pilot/tools/schema_prompt_compiler.py` |
| 71 | A | 13,024 | `8cf7c96db60aa59d` | `examples/expert_feedback_pilot/tools/targeted_evidence_locator.py` |
| 72 | A | 22,343 | `08ed08b2caaeca69` | `proposed_schemas/catalysis_expert_feedback_schema_v0_2.yaml` |
| 73 | A | 22,810 | `a58e09a1ca6e6b9f` | `proposed_schemas/catalysis_expert_feedback_schema_v0_3.yaml` |
| 74 | A | 38,299 | `ca3cb370281b7ea3` | `proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml` |
| 75 | M | 9,106 | `c3180f06fcbc97b0` | `proposed_schemas/evidence_context_schema_v1.yaml` |
| 76 | A | 7,838 | `5627e4c5e30f148a` | `proposed_schemas/expert_feedback_extraction_contract_v0_1.yaml` |
| 77 | M | 959 | `db542e0e9c3ad4c8` | `requirements.txt` |
| 78 | M | 3,337 | `242f8abaa1f480dc` | `scripts/phase3_extraction_patch.py` |
| 79 | M | 19,729 | `434ce5442ebed1bb` | `scripts/phase3_f02_e2e_execution.py` |
| 80 | M | 12,110 | `1c2f0bb2fbe275ef` | `scripts/phase3_repair_rerun.py` |

合计 80 件 / 6,234,344 B。

本表逐行按**合并后的 main 树**复算过一次（`git ls-tree -r -l` 取字节 + `git cat-file blob` 重算 SHA256，而非只比总量），
复算暴露的唯一失配是 `README.md` 行——它记录的是清单签发之后又被编辑过一次的状态，已按上表订正。
「生成器重跑输出与磁盘清单恒等」只证明自洽，不证明对盘，故此处以提交树为唯一真源。
