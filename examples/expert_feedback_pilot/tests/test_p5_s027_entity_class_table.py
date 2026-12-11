"""P5-S02.7: 出口记录类型必须全部进概念层表，否则融合层丢行且自检只有布尔红。

真实批次现象：DOC009/characterization/chunk_002 恢复后开始产出 PeakSignal（v0.4 里
`extends: CharacterizationFeature`），而 ENTITY_CLASS 表还是 S02.6 那批的类型集合，
于是这 2 行既不进实体层也不进事实层，self_checks 的
every_raw_record_accounted_exactly_once / no_record_lost_between_exit_and_fusion 双双变红。
修的是表的覆盖面，不是判据：未知类型仍必须落进 unclassified，不许默认吞掉。
"""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

PILOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS = PILOT / "tools"
sys.path.insert(0, str(TOOLS))

SCHEMA_V04 = PILOT.parent.parent / "proposed_schemas" / "catalysis_expert_feedback_schema_v0_4.yaml"


def extends_map() -> dict:
    """从冻结的 v0.4 契约里读 record_types 的 extends 声明（只读，不改契约）。"""
    import yaml
    doc = yaml.safe_load(SCHEMA_V04.read_text(encoding="utf-8"))
    out = {}
    for name, body in (doc.get("record_types") or {}).items():
        parent = (body or {}).get("extends")
        if parent:
            out[name] = parent
    return out


class EntityClassTableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pilot_entity_fusion as fusion
        cls.ENTITY_CLASS = fusion.ENTITY_CLASS
        cls.ENTITY_LAYERS = fusion.ENTITY_LAYERS
        cls.FACT_LAYERS = fusion.FACT_LAYERS
        cls.extends = extends_map()

    def test_exit_record_types_are_all_classified(self):
        path = PILOT / "output_s027" / "final_knowledge" / "records.jsonl"
        if not path.exists():
            self.skipTest(f"本批出口未装机：{path}")
        types = {json.loads(l)["record_type"] for l in path.read_text(encoding="utf-8").splitlines() if l.strip()}
        self.assertEqual(sorted(types - set(self.ENTITY_CLASS)), [],
                         "出口里有类型未进概念层表，融合层会静默丢行")

    def test_peak_signal_inherits_characterization_feature_layer(self):
        # 判据来自 v0.4 自己的 extends 声明，不是本表新造的语义。
        self.assertEqual(self.extends.get("PeakSignal"), "CharacterizationFeature")
        self.assertEqual(self.ENTITY_CLASS.get("PeakSignal"), self.ENTITY_CLASS["CharacterizationFeature"])

    def test_unknown_type_has_no_silent_default(self):
        # 阳性对照：新增的覆盖面不得把"不认识"变成"默默归类"。
        self.assertIsNone(self.ENTITY_CLASS.get("DefinitelyNotARecordType"))

    def test_classified_layers_are_disjoint(self):
        layers = set(self.ENTITY_CLASS.values())
        self.assertFalse(layers - (self.ENTITY_LAYERS | self.FACT_LAYERS),
                         f"概念层落在实体/事实两层之外：{layers - (self.ENTITY_LAYERS | self.FACT_LAYERS)}")
        self.assertFalse(self.ENTITY_LAYERS & self.FACT_LAYERS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
