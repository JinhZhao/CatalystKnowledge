"""Deterministic + mutation tests for S02.2 expert relation index and bounded expansion."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(REPO / "src"))

import yaml  # noqa: E402

import expert_knowledge_index as eki  # noqa: E402

REGISTRY_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_candidate_v0_2.jsonl"
RUNTIME_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_runtime_v0_4.yaml"
CROSSWALK_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_predicate_crosswalk_v0_3.yaml"

TERMS = [
    {"registry_id": "characterization_technique", "term_id": "SS_NMR", "relation_refs": ["has_metric"],
     "parent_refs": [], "canonical_label": {"en": "SS_NMR"}},
    {"registry_id": "characterization_metric", "term_id": "SS_NMR::coordination", "relation_refs": ["has_metric", "measured_as"],
     "parent_refs": ["characterization_technique:SS_NMR"], "canonical_label": {"en": "coordination"}},
    {"registry_id": "characterization_metric", "term_id": "SS_NMR::q_speciation", "relation_refs": ["has_metric"],
     "parent_refs": ["characterization_technique:SS_NMR"], "canonical_label": {"en": "Qn"}},
    {"registry_id": "metric_unit", "term_id": "ppm", "relation_refs": ["has_field"],
     "parent_refs": ["characterization_metric:SS_NMR::coordination"], "canonical_label": {"en": "ppm"}},
    {"registry_id": "broken", "term_id": "no_separator", "relation_refs": [], "parent_refs": ["not-a-ref"]},
    {"registry_id": "broken", "term_id": "dangling", "relation_refs": [], "parent_refs": ["ghost_registry:ghost_term"]},
]
PROFILE_WITH_METRICS = {"profile_id": "p_metrics", "relation_catalog_refs": ["has_metric", "measured_as"]}
PROFILE_PARENTS_ONLY = {"profile_id": "p_parents", "relation_catalog_refs": ["measured_by"]}
PROFILE_DEEP = {"profile_id": "p_deep", "relation_catalog_refs": ["has_metric", "measured_as", "has_field"]}


def synthetic_policy(maximum_hops=1, default_hops=0):
    return {"default_hops": default_hops, "maximum_hops": maximum_hops, "on_hit_load": [], "efficiency_guard": {}}


class S02KnowledgeIndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.terms = [json.loads(line) for line in REGISTRY_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
        cls.runtime = yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8"))
        cls.crosswalk = yaml.safe_load(CROSSWALK_PATH.read_text(encoding="utf-8"))["crosswalk"]["rows"]
        cls.index = eki.build_expert_relation_index(cls.terms)
        cls.profiles = {p["profile_id"]: p for p in cls.runtime["extraction_profiles"]}
        cls.toy = eki.build_expert_relation_index(copy.deepcopy(TERMS))

    def test_index_reports_edges_and_bad_refs_instead_of_dropping_them(self):
        self.assertEqual(self.toy["stats"]["hierarchy_edges"], 3)
        self.assertEqual(self.toy["malformed_parent_refs"], ["broken:no_separator<-not-a-ref"])
        self.assertEqual(self.toy["dangling_parent_refs"], ["broken:dangling->ghost_registry:ghost_term"])

    def test_real_registry_hierarchy_inventory_is_stable(self):
        stats = self.index["stats"]
        self.assertEqual(stats["terms"], len(self.terms))
        self.assertEqual(stats["hierarchy_edges"], 593)
        self.assertEqual(stats["terms_with_children"], 126)
        self.assertEqual(self.index["malformed_parent_refs"], [])
        self.assertEqual(self.index["dangling_parent_refs"], [])

    def test_child_index_inverts_parent_index(self):
        for child, parents in self.index["parents"].items():
            for parent in parents:
                self.assertIn(child, self.index["children"][parent])

    def test_profile_declaring_the_child_relation_loads_scoped_metrics(self):
        expansion = eki.expand_term_neighborhood(self.toy, "characterization_technique:SS_NMR",
                                                 profile=PROFILE_WITH_METRICS, hops=1)
        self.assertEqual(sorted(n["term_id"] for n in expansion["neighbors"]),
                         ["SS_NMR::coordination", "SS_NMR::q_speciation"])
        self.assertEqual({e["predicate"] for e in expansion["edges"]}, {"HAS_METRIC"})
        self.assertEqual(expansion["executed_hops"], 1)

    def test_profile_that_does_not_declare_the_child_relation_loads_nothing(self):
        expansion = eki.expand_term_neighborhood(self.toy, "characterization_technique:SS_NMR",
                                                 profile=PROFILE_PARENTS_ONLY, hops=1)
        self.assertEqual(expansion["neighbors"], [])

    def test_relation_gate_and_hop_gate_are_independent(self):
        # has_field edges are not declared, so depth alone cannot reach the grandchild.
        shallow = eki.expand_term_neighborhood(self.toy, "characterization_technique:SS_NMR",
                                               profile=PROFILE_WITH_METRICS, hops=2)
        self.assertNotIn("metric_unit:ppm", set(shallow["loaded_term_ids"]))
        # Declaring the edge lets it load, but only once the hop budget reaches it.
        at_one_hop = eki.expand_term_neighborhood(self.toy, "characterization_technique:SS_NMR",
                                                 profile=PROFILE_DEEP, hops=1)
        self.assertNotIn("metric_unit:ppm", set(at_one_hop["loaded_term_ids"]))
        at_two_hops = eki.expand_term_neighborhood(self.toy, "characterization_technique:SS_NMR",
                                                  profile=PROFILE_DEEP, hops=2)
        self.assertIn("metric_unit:ppm", set(at_two_hops["loaded_term_ids"]))
        self.assertEqual(at_two_hops["executed_hops"], 2)

    def test_zero_hop_policy_returns_only_the_root(self):
        expansion = eki.expand_term_neighborhood(self.toy, "characterization_technique:SS_NMR",
                                                 profile=PROFILE_DEEP, hops=0)
        self.assertEqual(expansion["neighbors"], [])
        self.assertEqual(expansion["loaded_term_ids"], ["characterization_technique:SS_NMR"])

    def test_knowledge_for_hit_uses_policy_ceiling_and_marks_registry_layer(self):
        hit = eki.knowledge_for_hit(self.toy, synthetic_policy(maximum_hops=1),
                                    {"registry_id": "characterization_technique", "term_id": "SS_NMR"},
                                    PROFILE_WITH_METRICS)
        self.assertEqual(hit["neighbor_count"], 2)
        self.assertEqual(hit["runtime_maximum_hops"], 1)
        self.assertEqual(hit["runtime_default_hops"], 0)
        self.assertFalse(hit["is_document_fact"])
        self.assertEqual(hit["knowledge_layer"], "EXPERT_REGISTRY_HIERARCHY")

    def test_mutation_raising_hop_ceiling_reaches_the_grandchild(self):
        strict = eki.knowledge_for_hit(self.toy, synthetic_policy(maximum_hops=1),
                                        {"registry_id": "characterization_technique", "term_id": "SS_NMR"},
                                        PROFILE_DEEP)
        loose = eki.knowledge_for_hit(self.toy, synthetic_policy(maximum_hops=2),
                                      {"registry_id": "characterization_technique", "term_id": "SS_NMR"},
                                      PROFILE_DEEP)
        self.assertEqual(strict["neighbor_count"], 2)
        self.assertEqual(loose["neighbor_count"], 3)
        self.assertIn("metric_unit:ppm", set(loose["loaded_term_ids"]))

    def test_candidate_hit_without_vocabulary_ref_gets_no_expert_knowledge(self):
        self.assertIsNone(eki.knowledge_for_hit(self.index, eki.hop_policy(self.runtime), None,
                                                self.profiles["solid_state_nmr_peak_and_assignment"]))

    def test_hit_term_absent_from_registry_is_reported_not_guessed(self):
        result = eki.knowledge_for_hit(self.index, eki.hop_policy(self.runtime),
                                       {"registry_id": "characterization_technique", "term_id": "NOT_A_TERM"},
                                       self.profiles["characterization_measurement"])
        self.assertEqual(result["skip_reason"], "HIT_TERM_NOT_IN_REGISTRY")
        self.assertEqual(result["neighbors"], [])
        self.assertFalse(result["root_in_registry"])

    def test_hop_policy_comes_from_runtime_lazy_loading(self):
        policy = eki.hop_policy(self.runtime)
        lazy = self.runtime["lazy_loading"]
        self.assertEqual(policy["maximum_hops"], lazy["same_class_expansion"]["maximum_hops"])
        self.assertEqual(policy["default_hops"], lazy["same_class_expansion"]["default_hops"])
        self.assertIn("direct_parent_terms", policy["on_hit_load"])
        self.assertTrue(policy["efficiency_guard"]["never_inject_entire_registry_into_prompt"])

    def test_real_ss_nmr_neighborhood_is_exactly_its_two_scoped_metrics(self):
        expansion = eki.expand_term_neighborhood(self.index, "characterization_technique:SS_NMR",
                                                 profile=self.profiles["solid_state_nmr_peak_and_assignment"], hops=1)
        self.assertEqual(sorted(n["term_id"] for n in expansion["neighbors"]),
                         ["SS_NMR::coordination_environment", "SS_NMR::q_speciation"])

    def test_registry_only_relations_never_become_document_relation_tasks(self):
        catalog = eki.build_profile_relation_catalog(self.runtime["extraction_profiles"], self.crosswalk)
        for profile_id, tasks in catalog["relation_tasks"].items():
            for task in tasks:
                self.assertTrue(task["canonical_predicate"])
                source = next(row for row in self.crosswalk if row["source_id"] == task["source_relation_id"])
                self.assertEqual(source["record_layer"], "document_instance")
        measurement = {row["source_relation_id"]: row["skip_reason"] for row in catalog["skipped"]["characterization_measurement"]}
        self.assertEqual(measurement.get("has_metric"), "NO_CROSSWALK_ROW")
        self.assertEqual(measurement.get("measured_by"), "REGISTRY_ONLY_NOT_DOCUMENT_FACT")
        self.assertEqual([t["canonical_predicate"] for t in catalog["relation_tasks"]["characterization_measurement"]], [])

    def test_unresolved_relation_is_skipped_without_a_substitute_predicate(self):
        catalog = eki.build_profile_relation_catalog(self.runtime["extraction_profiles"], self.crosswalk)
        performance = catalog["relation_tasks"]["reaction_performance_measurement_chain"]
        skipped = {row["source_relation_id"]: row["skip_reason"] for row in catalog["skipped"]["reaction_performance_measurement_chain"]}
        self.assertEqual(skipped.get("applied_to"), "UNRESOLVED_RELATION_TARGET")
        self.assertNotIn("APPLIED_TO", {task["canonical_predicate"] for task in performance})
        self.assertEqual({task["canonical_predicate"] for task in performance}, {"HAS_PROPERTY"})

    def test_mutation_removing_crosswalk_row_is_visible_as_a_skip(self):
        without_contains = [row for row in self.crosswalk if row["source_id"] != "contains"]
        catalog = eki.build_profile_relation_catalog(self.runtime["extraction_profiles"], without_contains)
        skipped = {row["source_relation_id"]: row["skip_reason"] for row in catalog["skipped"]["catalyst_composition_and_preparation"]}
        self.assertEqual(skipped.get("contains"), "NO_CROSSWALK_ROW")
        self.assertNotIn("HAS_COMPONENT", {t["canonical_predicate"] for t in catalog["relation_tasks"]["catalyst_composition_and_preparation"]})

    def test_expanded_ids_are_always_a_small_slice_of_the_registry(self):
        loaded = set()
        for key in list(self.index["nodes"])[:200]:
            expansion = eki.expand_term_neighborhood(self.index, key,
                                                     profile=self.profiles["characterization_measurement"], hops=1)
            loaded.update(expansion["loaded_term_ids"])
        self.assertTrue(loaded <= set(self.index["nodes"]))
        self.assertLess(len(loaded) / len(self.index["nodes"]), 0.2)


if __name__ == "__main__":
    unittest.main()
