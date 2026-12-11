"""P5-S02.7 T03：认知型整理只读一条通道，会把别的通道已经抽到的认知型记录整条丢掉。

现象：pilot_epistemic_knowledge.py 的 chunk_keys() 把 glob 写死成 `*/mechanism_argument_and_evidence/chunk_*.json`。
本批三篇的该档案在契约门前就被整档跳过（该 profile 契约点名的 Record Type 'Assertion' 未被冻结的 Schema v0.4
声明），盘上零产物；而 catalyst_composition_and_preparation / characterization_measurement /
reaction_performance_measurement_chain 三条通道已经真实产出 9 条 Claim 和 7 条 Observation，且这些类型都在
TYPE_TO_CATEGORY / SUPPORT_KIND 里。写死通道＝"已有定义未接入"（PI §5 四类归因的第一类），
不是原文没有认知型知识。

同时守住语义：非认知型的实体/数值记录不能因为改通道就被塞进 epistemic_support_records.jsonl。
交付批 S02.6 的支持层里只有 Evidence/Observation/NegativeResult（见 output_s026/epistemic 台账），
把 CatalystSample/QuantityRecord 混进去会改掉那张表的含义。所以第三类记录必须单独计入对账，
既不丢信息也不进表。
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

PILOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS = PILOT / "tools"
sys.path.insert(0, str(TOOLS))

MECH = "mechanism_argument_and_evidence"
PERF = "reaction_performance_measurement_chain"
MANAGED = ("P5_EXTRACT_ROOT", "P5_RECOVERY_ROOT", "P5_T05_OUT_DIR", "P5_ROUTE_PLAN_DIR", "P5_IR_DIR",
           "P5_CHAIN_DIR", "P5_FINAL_KNOWLEDGE_DIR", "LLM_API_KEY", "LLM_API_BASE")

SENTENCE = ("Ni-Pd/CeO2 shows superior low-temperature conversion because hydrogen spillover from "
            "the metal activates the support oxygen.")


def rec(rid, rtype, label):
    return {"record_id": rid, "record_type": rtype, "document_id": "DOCX",
            "surface_form": SENTENCE, "canonical_label": label,
            "origin": "AUTHOR_STATED", "information_status": "REPORTED", "mapping_status": "MAPPED",
            "source_anchors": [{"element_id": "p1_e0001", "page": 1, "locator": "line 3",
                                "element_type": "BODY_TEXT"}],
            "fields": {"statement": SENTENCE}}


@contextlib.contextmanager
def fake_batch(extra_profiles=True):
    """在临时根上摆一个两通道抽取 run，然后在纯离线环境里重载整理模块。"""
    root = pathlib.Path(tempfile.mkdtemp(prefix="p5_epis_channel_"))
    run = root / "llm_extractions" / "llm_run_TEST"
    blocks = {MECH: [rec("r1", "MechanismConcept", "hydrogen spillover")]}
    if extra_profiles:
        blocks[PERF] = [rec("r2", "Claim", "Ni-Pd/CeO2 low-temperature activity"),
                        rec("r3", "Observation", "conversion at 150 C"),
                        rec("r4", "CatalystSample", "Ni-Pd/CeO2"),
                        rec("r5", "QuantityRecord", "conversion = 92%")]
    for profile, records in blocks.items():
        d = run / "DOCX" / profile
        d.mkdir(parents=True, exist_ok=True)
        (d / "chunk_001.json").write_text(json.dumps(
            {"status": "VALID", "records": records, "relations": [], "unresolved": []},
            ensure_ascii=False), encoding="utf-8")
    (run / "run_manifest.json").write_text(json.dumps(
        {"created_at": "2026-12-08T00:00:00+00:00", "llm_calls": 0, "knowledge_channels": {},
         "skipped_profiles": {}}), encoding="utf-8")
    saved = {k: os.environ.get(k) for k in MANAGED}
    try:
        for key in MANAGED:
            os.environ.pop(key, None)
        os.environ["P5_EXTRACT_ROOT"] = str(run.parent)
        os.environ["P5_RECOVERY_ROOT"] = str(root / "auto_recovery")
        os.environ["P5_T05_OUT_DIR"] = str(root / "epistemic")
        import pilot_epistemic_knowledge as ek
        yield importlib.reload(ek), run, root
    finally:
        for key, value in saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value
        shutil.rmtree(root, ignore_errors=True)


def chunks_of(ek, run):
    ek.DOCS = ("DOCX",)
    rows, ledger = ek.load_chunks("llm_run_TEST", None)
    return rows, ledger


class ChannelScopeTests(unittest.TestCase):
    def test_default_scope_reads_every_channel_that_produced_chunks(self):
        with fake_batch() as (ek, run, _root):
            keys = ek.chunk_keys(run)
        self.assertEqual({k[1] for k in keys}, {MECH, PERF},
                         "写死单通道：其他抽取通道里已产出的认知型记录根本进不了整理")

    def test_cognition_only_scope_still_available(self):
        # 阳性对照的反面：交付批口径要能复现——点名档案时只回该档案的块。
        with fake_batch() as (ek, run, _root):
            keys = ek.chunk_keys(run, (MECH,))
        self.assertEqual({k[1] for k in keys}, {MECH})

    def test_non_epistemic_records_do_not_enter_the_two_tables(self):
        with fake_batch() as (ek, run, _root):
            rows, _ledger = chunks_of(ek, run)
            texts = {"DOCX": {"p1_e0001": SENTENCE}}
            items, support, _others, _counters = ek.build_items(rows, texts, {}, {}, {}, {})
            types_in_tables = {r["record_type"] for r in items + support}
        self.assertEqual({r["record_type"] for r in items}, {"MechanismConcept", "Claim"})
        self.assertEqual({r["record_type"] for r in support}, {"Observation"})
        self.assertNotIn("CatalystSample", types_in_tables, "实体记录混进了认知型表，表义被改掉")
        self.assertNotIn("QuantityRecord", types_in_tables)

    def test_every_effective_record_is_accounted_for(self):
        with fake_batch() as (ek, run, _root):
            rows, _ledger = chunks_of(ek, run)
            texts = {"DOCX": {"p1_e0001": SENTENCE}}
            items, support, others, _c = ek.build_items(rows, texts, {}, {}, {}, {})
            merged_items = ek.annotate_and_merge(items)
            merged_support = ek.annotate_and_merge(support)
            merged_others = ek.annotate_and_merge(others)
            record_count = sum(len(x["records"]) for x in rows)
            self.assertEqual(sum(len(r["member_row_uids"]) for r in merged_items + merged_support)
                             + sum(len(r["member_row_uids"]) for r in merged_others), record_count)
            channels = {"3_任务规划": {"planned_tasks_per_document": {"DOCX": 1}}}
            ctl = ek.controls(merged_items, merged_support, merged_others, [], record_count,
                              texts, set(), ["CatalystSample", "QuantityRecord"], channels, rows)
            seven = next(c for c in ctl["checks"] if c["id"] == "CTL-7")
            self.assertTrue(seven["pass"], ctl["failed"])
            # 变异对照：第三类里悄悄少一条，对账必须报红（否则"不进表"就成了丢信息的后门）
            mutated = ek.controls(merged_items, merged_support, merged_others[:-1], [], record_count,
                                  texts, set(), ["CatalystSample", "QuantityRecord"], channels, rows)
            self.assertIn("CTL-7", [c["id"] for c in mutated["checks"] if not c["pass"]])


class MergeKeepsRecordTypesTests(unittest.TestCase):
    """本批真实踩到的隐藏路径：两条不同 Record Type 的记录陈述相同 → 合并后少数掉一种类型。

    CTL-19 因此会报"未映射类型集合 = 载荷实际集合"不成立（PeakSignal 在账上消失）。
    修法不是放宽尺子，而是让合并行逐条留下成员类型。
    """

    def test_merged_row_keeps_every_member_record_type(self):
        with fake_batch() as (ek, run, _root):
            d = run / "DOCX" / PERF
            art = json.loads((d / "chunk_001.json").read_text(encoding="utf-8"))
            twin = dict(art["records"][2])          # 与 CatalystSample 同陈述、不同类型
            twin["record_id"] = "r6"
            twin["record_type"] = "ConditionSet"
            art["records"].append(twin)
            (d / "chunk_001.json").write_text(json.dumps(art, ensure_ascii=False), encoding="utf-8")
            rows, _ledger = chunks_of(ek, run)
            texts = {"DOCX": {"p1_e0001": SENTENCE}}
            items, support, others, _c = ek.build_items(rows, texts, {}, {}, {}, {})
            merged = ek.annotate_and_merge(others)
            record_count = sum(len(x["records"]) for x in rows)
            dual = [r for r in merged if len(r["member_row_uids"]) > 1]
            self.assertTrue(dual, "夹具没造出跨类型合并")
            self.assertIn("ConditionSet", dual[0]["member_record_types"])
            self.assertIn("CatalystSample", dual[0]["member_record_types"])
            unmapped = sorted({str(rec.get("record_type")) for ch in rows for rec in ch["records"]
                               if str(rec.get("record_type")) not in ek.TYPE_TO_CATEGORY
                               and str(rec.get("record_type")) not in ek.SUPPORT_TYPES})
            ctl = ek.controls(ek.annotate_and_merge(items), ek.annotate_and_merge(support), merged,
                              [], record_count, texts, set(), unmapped,
                              {"3_任务规划": {"planned_tasks_per_document": {"DOCX": 1}}}, rows)
            bad19 = [c["id"] for c in ctl["checks"] if not c["pass"] and c["id"] == "CTL-19"]
            self.assertEqual(bad19, [], ctl["failed"])
            hidden = json.loads(json.dumps(merged, ensure_ascii=False))
            hit = next(r for r in hidden if len(r["member_record_types"]) > 1)
            hit["member_record_types"] = hit["member_record_types"][:1]
            ctl2 = ek.controls(ek.annotate_and_merge(items), ek.annotate_and_merge(support), hidden,
                               [], record_count, texts, set(), unmapped,
                               {"3_任务规划": {"planned_tasks_per_document": {"DOCX": 1}}}, rows)
            self.assertIn("CTL-19", [c["id"] for c in ctl2["checks"] if not c["pass"]],
                          "尺子抓不住被隐藏的成员类型")


class EvidenceConnectionDiagnosisTests(unittest.TestCase):
    """连线表为 0 必须是可归因的真实状态，不能是静默的空层。

    本批实测：16 条认知型/支持层记录没有一个显式引用字段，76 条关系边的 subject 全落在
    CatalystSample/CharacterizationProcess 等实体记录上——机理条目与关系层没贯通（§5 第二类归因）。
    报零要配阳性对照：给一条带 evidence_refs 的记录，连线必须非空且发现项不再出现。
    """

    def _build(self, ek, run, mutate=None):
        d = run / "DOCX" / PERF
        art = json.loads((d / "chunk_001.json").read_text(encoding="utf-8"))
        if mutate:
            mutate(art["records"])
        (d / "chunk_001.json").write_text(json.dumps(art, ensure_ascii=False), encoding="utf-8")
        rows, _ = chunks_of(ek, run)
        texts = {"DOCX": {"p1_e0001": SENTENCE}}
        items, support, _others, _c = ek.build_items(rows, texts, {}, {}, {}, {})
        items, support = ek.annotate_and_merge(items), ek.annotate_and_merge(support)
        links = ek.connect_evidence(items, support)
        return ek.connection_diagnosis(items, support, links), links

    def test_zero_links_are_attributed_not_silent(self):
        with fake_batch() as (ek, run, _root):
            diag, links = self._build(ek, run)
        self.assertEqual(links, [], "夹具里本不该有显式引用")
        self.assertEqual(diag["evidence_links"], 0)
        self.assertEqual(diag["merged_rows"], 3, "夹具里 MechanismConcept + Claim + Observation 各 1 条")
        self.assertEqual(diag["member_records"], 3)
        self.assertEqual(diag["records_with_explicit_ref_field"], 0)
        self.assertEqual(diag["relation_edges_rooted_at_cognition_record"], 0)
        self.assertTrue(diag["attributed_to_missing_reference_layer"])
        finds = ek.findings({"1_定义_Schema": {}, "2_路由": {}, "3_任务规划": {}, "4_Prompt注入": {}},
                            {}, [], cognition_chunks=1, connection=diag)
        f = next(x for x in finds if x["id"] == "FIND-T05-005")
        self.assertEqual(f["evidence"]["member_records"], 3)
        self.assertIn("第二类", f["attribution"])
        self.assertIn("关系层未贯通", f["title"])

    def test_positive_control_finding_disappears_when_a_link_exists(self):
        def link(records):
            claim = next(r for r in records if r["record_type"] == "Claim")
            claim["fields"]["evidence_refs"] = ["r3"]      # 指向同块的 Observation

        with fake_batch() as (ek, run, _root):
            diag, links = self._build(ek, run, link)
        self.assertGreaterEqual(len(links), 1, "加了显式引用还是空表＝尺子没读数据")
        self.assertGreaterEqual(diag["evidence_links"], 1)
        self.assertFalse(diag["attributed_to_missing_reference_layer"])
        finds = ek.findings({"1_定义_Schema": {}, "2_路由": {}, "3_任务规划": {}, "4_Prompt注入": {}},
                            {}, [], cognition_chunks=1, connection=diag)
        self.assertNotIn("FIND-T05-005", [x["id"] for x in finds])


if __name__ == "__main__":
    unittest.main(verbosity=2)
