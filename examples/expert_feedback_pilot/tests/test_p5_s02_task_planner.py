"""Deterministic + mutation tests for S02.3 catalog-driven extraction task planning."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TOOLS))

import yaml  # noqa: E402

import expert_knowledge_index as eki  # noqa: E402
import extraction_task_planner as etp  # noqa: E402

RUNTIME_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_runtime_v0_4.yaml"
CROSSWALK_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_predicate_crosswalk_v0_3.yaml"
SCHEMA_PATH = REPO / "proposed_schemas" / "catalysis_expert_feedback_schema_v0_4.yaml"


def route(task_id, family, term_id, profile_id="p", anchors=True):
    return {
        "route_task_id": task_id,
        "registry_family": family,
        "vocabulary_ref": {"registry_id": family, "term_id": term_id},
        "profile_id": profile_id,
        "mapping_status": "EXACT",
        "mention_count": 1,
        "source_anchors": [{"element_id": f"{task_id}-E1", "document_id": "D1"}] if anchors else [],
    }


def catalog_for(refs, crosswalk, profile_id="p"):
    built = eki.build_profile_relation_catalog([{"profile_id": profile_id, "relation_catalog_refs": refs}], crosswalk)
    return built["relation_tasks"][profile_id], built["skipped"][profile_id]


class S02TaskPlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.runtime = yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8"))
        cls.crosswalk = yaml.safe_load(CROSSWALK_PATH.read_text(encoding="utf-8"))["crosswalk"]["rows"]
        cls.bindings = etp.build_record_type_index(cls.schema)
        cls.contract = etp.build_predicate_contract(cls.schema)

    def plan(self, refs, routes, profile_id="p"):
        tasks, skipped = catalog_for(refs, self.crosswalk, profile_id)
        return etp.plan_extraction_tasks(
            document_id="D1", contract=self.contract, bindings=self.bindings,
            catalog_tasks_by_profile={profile_id: tasks}, routes=routes,
            catalog_skipped_by_profile={profile_id: skipped},
        )

    def task(self, result, predicate):
        rows = [row for row in result["extraction_tasks"] if row["canonical_predicate"] == predicate]
        self.assertEqual(len(rows), 1, f"expected exactly one {predicate} task in {[t['canonical_predicate'] for t in result['extraction_tasks']]}")
        return rows[0]

    # --- contract inputs come from the expert schema, not from constants in code ---

    def test_record_type_index_comes_from_schema_bindings(self):
        self.assertEqual(len(self.bindings), len(self.schema["registry_instance_bindings"]))
        self.assertEqual(self.bindings["catalyst_type"]["instance_record_types"], ["Catalyst"])
        self.assertEqual(self.bindings["characterization_technique"]["instance_record_types"], ["CharacterizationProcess"])
        self.assertEqual(self.bindings["support"]["instance_record_types"], ["Support"])

    def test_predicate_contract_separates_document_and_registry_layers(self):
        self.assertEqual(len(self.contract), 41)
        document_rows = [name for name, row in self.contract.items() if row["layer"] == "document_instance"]
        self.assertEqual(len(document_rows), 34)
        self.assertEqual(self.contract["SUBCLASS_OF"]["layer"], "registry_only")
        self.assertEqual(self.contract["SUPPORTED_ON"]["range"], {"Support"})

    # --- gating ---

    def test_registry_only_predicate_never_becomes_a_task(self):
        synthetic_contract = {"HAS_METRIC": {"domain": {"CharacterizationTechnique"}, "range": {"RegistryMetric"},
                                             "layer": "registry_only", "row": {}}}
        synthetic_catalog = {"p": [{"source_relation_id": "has_metric", "canonical_predicate": "HAS_METRIC",
                                    "subject_type": "Technique", "object_type": "Metric", "mapping_status": "MAPPED",
                                    "directionality": "DIRECTED", "guardrail": None, "qualifier_handling": None}]}
        result = etp.plan_extraction_tasks(document_id="D1", contract=synthetic_contract, bindings=self.bindings,
                                           catalog_tasks_by_profile=synthetic_catalog,
                                           routes=[route("TASK0001", "characterization_technique", "XPS")])
        self.assertEqual(result["extraction_tasks"], [])
        self.assertEqual([row["skip_reason"] for row in result["extraction_task_skips"]],
                         ["REGISTRY_ONLY_PREDICATE_NOT_DOCUMENT_FACT"])

    def test_predicate_absent_from_schema_contract_is_skipped(self):
        synthetic_contract = {"HAS_COMPONENT": self.contract["HAS_COMPONENT"]}
        synthetic_catalog = {"p": [{"source_relation_id": "invented", "canonical_predicate": "MADE_OF",
                                    "subject_type": "Catalyst", "object_type": "Component", "mapping_status": "MAPPED",
                                    "directionality": "DIRECTED", "guardrail": None, "qualifier_handling": None}]}
        result = etp.plan_extraction_tasks(document_id="D1", contract=synthetic_contract, bindings=self.bindings,
                                           catalog_tasks_by_profile=synthetic_catalog,
                                           routes=[route("TASK0001", "catalyst_type", "zeolite")])
        self.assertEqual([row["skip_reason"] for row in result["extraction_task_skips"]],
                         ["PREDICATE_NOT_IN_SCHEMA_CONTRACT"])
        self.assertEqual(result["extraction_tasks"], [])

    def test_unresolved_relation_target_is_skipped_without_blocking_other_relations(self):
        # SCP-001: applied_to has no resolved target in crosswalk v0.3; has_property must survive.
        result = self.plan(["applied_to", "has_property"],
                           [route("TASK0001", "catalyst_type", "H-ZSM-5"),
                            route("TASK0002", "property", "conversion")])
        skipped = {row["skip_reason"]: row for row in result["extraction_task_skips"]}
        self.assertIn("UNRESOLVED_RELATION_TARGET", skipped)
        self.assertEqual(skipped["UNRESOLVED_RELATION_TARGET"]["source_relation_id"], "applied_to")
        self.assertEqual(self.task(result, "HAS_PROPERTY")["task_status"], etp.GROUNDED_BOTH)
        self.assertEqual(result["extraction_task_summary"]["task_count"], 1)

    # --- grounding ---

    def test_both_endpoints_ground_from_bound_routes_and_keep_anchors(self):
        result = self.plan(["supported_on"],
                           [route("TASK0001", "catalyst_type", "Pt/Al2O3"),
                            route("TASK0002", "support", "Al2O3")])
        task = self.task(result, "SUPPORTED_ON")
        self.assertEqual(task["task_status"], etp.GROUNDED_BOTH)
        self.assertTrue(task["prompt_eligible"])
        self.assertEqual([c["route_task_id"] for c in task["subject_candidates"]], ["TASK0001"])
        self.assertEqual([c["route_task_id"] for c in task["object_candidates"]], ["TASK0002"])
        self.assertEqual(task["object_candidates"][0]["source_anchors"][0]["element_id"], "TASK0002-E1")
        self.assertFalse(task["is_document_fact"])

    def test_single_endpoint_grounding_names_the_missing_side(self):
        result = self.plan(["contains"], [route("TASK0001", "catalyst_type", "Cu-SSZ-13")])
        task = self.task(result, "HAS_COMPONENT")
        self.assertEqual(task["task_status"], etp.GROUNDED_ONE)
        self.assertIn("MISSING_ENDPOINT_CANDIDATE: object", task["notes"])
        self.assertEqual(task["object_candidates"], [])

    def test_no_endpoint_candidate_is_reported_instead_of_fabricated(self):
        refs = ["contains", "supported_on", "modified_by", "prepared_by"]
        result = self.plan(refs, [])
        self.assertEqual(len(result["extraction_tasks"]), len(refs))
        for task in result["extraction_tasks"]:
            self.assertEqual(task["task_status"], etp.NOT_GROUNDED)
            self.assertFalse(task["prompt_eligible"])
            self.assertEqual(task["subject_candidates"], [])
            self.assertEqual(task["object_candidates"], [])
        summary = result["extraction_task_summary"]
        self.assertEqual(summary["not_grounded_in_document"], len(refs))
        self.assertEqual(summary["prompt_eligible_task_count"], 0)

    def test_same_type_predicate_requires_two_distinct_instances(self):
        single = self.plan(["synergizes_with"], [route("TASK0001", "promoter", "K")])
        self.assertEqual(self.task(single, "SYNERGIZES_WITH")["task_status"], etp.NEEDS_SECOND)
        pair = self.plan(["synergizes_with"], [route("TASK0001", "promoter", "K"),
                                               route("TASK0002", "promoter", "Cu")])
        self.assertEqual(self.task(pair, "SYNERGIZES_WITH")["task_status"], etp.GROUNDED_BOTH)

    def test_routes_without_schema_binding_produce_no_invented_record_type(self):
        result = self.plan(["has_property"], [route("TASK0001", "characterization_technique_candidate", "NMR")])
        self.assertEqual(result["routes_without_schema_binding"], {"characterization_technique_candidate": 1})
        self.assertNotIn("CatalystComponent", result["endpoint_candidates_by_record_type"])
        self.assertEqual(self.task(result, "HAS_PROPERTY")["task_status"], etp.NOT_GROUNDED)

    def test_empty_anchor_route_is_still_a_candidate_but_carries_no_anchor(self):
        result = self.plan(["supported_on"], [route("TASK0001", "catalyst_type", "Z", anchors=False),
                                              route("TASK0002", "support", "Al2O3", anchors=False)])
        task = self.task(result, "SUPPORTED_ON")
        self.assertEqual(task["task_status"], etp.GROUNDED_BOTH)
        self.assertEqual(task["subject_candidates"][0]["source_anchors"], [])

    # --- catalog gap evidence (GAP-02 consequence) ---

    def test_characterization_catalog_gap_is_surfaced_not_promoted(self):
        result = self.plan(["has_metric", "measured_by", "measured_as"],
                           [route("TASK0001", "characterization_technique", "XPS")])
        self.assertEqual(result["extraction_tasks"], [])
        gaps = {row["canonical_predicate"]: row for row in result["expert_catalog_gap_suggestions"]}
        for predicate in ("USES_TECHNIQUE", "HAS_FEATURE", "HAS_CONDITION"):
            self.assertIn(predicate, gaps)
            self.assertFalse(gaps[predicate]["prompt_eligible"])
            self.assertFalse(gaps[predicate]["expert_catalog_declared"])
        self.assertEqual(result["extraction_task_summary"]["catalog_gap_suggestion_count"], len(gaps))

    def test_gap_suggestions_only_include_reachable_predicates(self):
        result = self.plan(["supported_on"], [route("TASK0001", "catalyst_type", "Z")])
        gaps = {row["canonical_predicate"] for row in result["expert_catalog_gap_suggestions"]}
        self.assertIn("HAS_PROPERTY", gaps)      # catalyst side is grounded
        self.assertIn("HAS_COMPONENT", gaps)     # reachable but not declared by this profile
        self.assertNotIn("SUPPORTED_ON", gaps)   # already planned by the catalog
        self.assertNotIn("PART_OF_PATHWAY", gaps)  # no mechanism route in scope

    # --- crosswalk vs schema endpoint reconciliation stays visible ---

    def test_crosswalk_source_type_mismatch_is_reported_but_does_not_drop_task(self):
        result = self.plan(["contains"], [route("TASK0001", "catalyst_type", "Pt/SAPO"),
                                          route("TASK0002", "component_category", "metal")])
        task = self.task(result, "HAS_COMPONENT")
        self.assertEqual(task["crosswalk_source_range"], "ActiveComponent")
        self.assertEqual(task["schema_range"], ["CatalystComponent"])
        self.assertFalse(task["endpoint_contract_reconciliation"]["source_range_in_schema_range"])
        self.assertIn("CROSSWALK_SOURCE_TYPE_NOT_IN_SCHEMA_ENDPOINT_UNION", task["notes"])
        self.assertEqual(task["task_status"], etp.GROUNDED_BOTH)

    # --- legacy cue reconciliation ---

    def test_cue_reconciliation_labels_cues_without_planned_tasks(self):
        result = self.plan(["prepared_by"], [route("TASK0001", "catalyst_type", "Z"),
                                             route("TASK0002", "preparation_technique", "impregnation")])
        cues = [{"source_relation_id": "has_metric"}, {"source_relation_id": "has_metric"},
                {"source_relation_id": "prepared_by"}]
        recon = etp.reconcile_relation_cues(cues, result["extraction_tasks"])
        self.assertEqual(recon["counts"]["CUE_WITHOUT_PLANNED_TASK"], 1)
        self.assertEqual(recon["counts"]["CUE_AND_PLANNED_TASK"], 1)
        self.assertEqual(recon["counts"]["PLANNED_TASK_WITHOUT_CUE"], 0)
        row = next(item for item in recon["rows"] if item["source_relation_id"] == "has_metric")
        self.assertEqual(row["cue_hit_count"], 2)
        self.assertEqual(row["planned_task_ids"], [])

    def test_cue_reconciliation_reports_task_without_any_cue_hit(self):
        result = self.plan(["supported_on"], [route("TASK0001", "catalyst_type", "Z"),
                                             route("TASK0002", "support", "TiO2")])
        recon = etp.reconcile_relation_cues([], result["extraction_tasks"])
        self.assertEqual(recon["counts"]["PLANNED_TASK_WITHOUT_CUE"], 1)
        self.assertEqual(recon["cue_source_relation_count"], 0)

    # --- summary must agree with the task rows it describes ---

    def test_summary_numbers_are_recomputable_from_task_rows(self):
        result = self.plan(["contains", "supported_on", "synergizes_with", "has_property"],
                           [route("TASK0001", "catalyst_type", "Z"),
                            route("TASK0002", "support", "Al2O3"),
                            route("TASK0003", "promoter", "K")])
        summary = result["extraction_task_summary"]
        tasks = result["extraction_tasks"]
        self.assertEqual(summary["task_count"], len(tasks))
        self.assertEqual(summary["prompt_eligible_task_count"], sum(1 for t in tasks if t["prompt_eligible"]))
        self.assertEqual(summary["not_grounded_in_document"],
                         sum(1 for t in tasks if t["task_status"] == etp.NOT_GROUNDED))
        self.assertEqual(sum(summary["skip_reason_counts"].values()), summary["skip_count"])

    # --- real expert data locks ---

    def test_real_profiles_without_routes_never_ground_a_relation(self):
        built = eki.build_profile_relation_catalog(self.runtime["extraction_profiles"], self.crosswalk)
        for profile_id, tasks in built["relation_tasks"].items():
            result = etp.plan_extraction_tasks(document_id="D1", contract=self.contract, bindings=self.bindings,
                                               catalog_tasks_by_profile={profile_id: tasks}, routes=[],
                                               catalog_skipped_by_profile={profile_id: built["skipped"][profile_id]})
            self.assertEqual(result["extraction_task_summary"]["prompt_eligible_task_count"], 0, profile_id)
            self.assertEqual(result["expert_catalog_gap_suggestions"], [])

    def test_real_catalyst_profile_declares_more_document_tasks_than_characterization(self):
        built = eki.build_profile_relation_catalog(self.runtime["extraction_profiles"], self.crosswalk)
        self.assertEqual(len(built["relation_tasks"]["characterization_measurement"]), 0)
        self.assertEqual(len(built["relation_tasks"]["solid_state_nmr_peak_and_assignment"]), 0)
        self.assertGreaterEqual(len(built["relation_tasks"]["catalyst_composition_and_preparation"]), 10)

    # --- mutation controls: each breakage changes behaviour in the expected direction ---

    def test_mutation_empty_binding_index_degrades_grounding_instead_of_inventing_it(self):
        routes = [route("TASK0001", "catalyst_type", "Z"), route("TASK0002", "support", "Al2O3")]
        baseline = self.plan(["supported_on"], routes)
        mutated_schema = copy.deepcopy(self.schema)
        mutated_schema["registry_instance_bindings"] = []
        mutated = etp.plan_extraction_tasks(
            document_id="D1", contract=self.contract, bindings=etp.build_record_type_index(mutated_schema),
            catalog_tasks_by_profile=baseline_tasks(baseline), routes=routes,
            catalog_skipped_by_profile={})
        self.assertEqual(mutated["endpoint_candidates_by_record_type"], {})
        self.assertEqual(self.task(mutated, "SUPPORTED_ON")["task_status"], etp.NOT_GROUNDED)
        self.assertEqual(mutated["extraction_task_summary"]["prompt_eligible_task_count"], 0)
        self.assertEqual(self.task(baseline, "SUPPORTED_ON")["task_status"], etp.GROUNDED_BOTH)

    def test_mutation_predicate_layer_flip_admits_a_registry_only_relation(self):
        synthetic_catalog = {"p": [{"source_relation_id": "has_metric", "canonical_predicate": "HAS_METRIC",
                                    "subject_type": "Technique", "object_type": "Metric", "mapping_status": "MAPPED",
                                    "directionality": "DIRECTED", "guardrail": None, "qualifier_handling": None}]}
        routes = [route("TASK0001", "characterization_technique", "XPS")]
        strict = etp.plan_extraction_tasks(document_id="D1", contract=self.contract, bindings=self.bindings,
                                           catalog_tasks_by_profile=synthetic_catalog, routes=routes)
        self.assertEqual(strict["extraction_tasks"], [])
        loosened = copy.deepcopy(self.contract)
        loosened["HAS_METRIC"] = {"domain": {"CharacterizationProcess"}, "range": {"Measurement"},
                                  "layer": "document_instance", "row": {}}
        loose = etp.plan_extraction_tasks(document_id="D1", contract=loosened, bindings=self.bindings,
                                          catalog_tasks_by_profile=synthetic_catalog, routes=routes)
        self.assertEqual(len(loose["extraction_tasks"]), 1)
        self.assertEqual(loose["extraction_tasks"][0]["task_status"], etp.GROUNDED_ONE)

    def test_mutation_wrong_domain_union_breaks_endpoint_grounding(self):
        routes = [route("TASK0001", "catalyst_type", "Z"), route("TASK0002", "support", "Al2O3")]
        baseline = self.plan(["supported_on"], routes)
        broken = copy.deepcopy(self.contract)
        broken["SUPPORTED_ON"] = {**broken["SUPPORTED_ON"], "domain": {"MechanismConcept"}}
        mutated = etp.plan_extraction_tasks(document_id="D1", contract=broken, bindings=self.bindings,
                                            catalog_tasks_by_profile=baseline_tasks(baseline), routes=routes,
                                            catalog_skipped_by_profile={})
        self.assertEqual(self.task(mutated, "SUPPORTED_ON")["task_status"], etp.GROUNDED_ONE)
        self.assertIn("MISSING_ENDPOINT_CANDIDATE: subject", self.task(mutated, "SUPPORTED_ON")["notes"])
        self.assertEqual(self.task(baseline, "SUPPORTED_ON")["task_status"], etp.GROUNDED_BOTH)


def baseline_tasks(result):
    rebuilt: dict[str, list[dict]] = {}
    for task in result["extraction_tasks"]:
        rebuilt.setdefault(task["profile_id"], []).append({
            "source_relation_id": task["source_relation_id"],
            "canonical_predicate": task["canonical_predicate"],
            "subject_type": task["crosswalk_source_domain"],
            "object_type": task["crosswalk_source_range"],
            "mapping_status": task["mapping_status"],
            "directionality": task["directionality"],
            "guardrail": task["guardrail"],
            "qualifier_handling": task["qualifier_handling"],
        })
    return rebuilt


class S02KnowledgeDrivenRuleTests(unittest.TestCase):
    """The PI-ruled knowledge-driven planning rules must guide retrieval without widening the contract."""

    PROFILE = "characterization_measurement"

    @classmethod
    def setUpClass(cls):
        cls.schema = yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.runtime = yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8"))
        cls.crosswalk = yaml.safe_load(CROSSWALK_PATH.read_text(encoding="utf-8"))["crosswalk"]["rows"]
        cls.bindings = etp.build_record_type_index(cls.schema)
        cls.contract = etp.build_predicate_contract(cls.schema)
        cls.rules = etp.build_knowledge_driven_rules(cls.runtime)

    def plan(self, routes, refs=(), profile_id=None, rules=None):
        profile_id = profile_id or self.PROFILE
        tasks, skipped = catalog_for(list(refs), self.crosswalk, profile_id)
        return etp.plan_extraction_tasks(
            document_id="D1", contract=self.contract, bindings=self.bindings,
            catalog_tasks_by_profile={profile_id: tasks}, routes=routes,
            catalog_skipped_by_profile={profile_id: skipped},
            rules_by_profile={profile_id: self.rules["profiles"][profile_id] if rules is None else rules},
            planning_metadata=self.rules["metadata"],
        )

    def rule(self, rule_id, routes=None, profile_id=None):
        rules = [row for row in self.rules["profiles"][profile_id or self.PROFILE] if row["rule_id"] == rule_id]
        self.assertEqual(len(rules), 1, rule_id)
        return self.plan(routes if routes is not None else [route("T1", "characterization_technique", "XPS")],
                         rules=rules)

    def rule_task(self, result, rule_id):
        rows = [task for task in result["extraction_tasks"] if task.get("rule_id") == rule_id]
        self.assertEqual(len(rows), 1, [t.get("rule_id") for t in result["extraction_tasks"]])
        return rows[0]

    # --- the declared rule set is legal against the frozen Schema, not against a relaxed one ---

    def test_every_declared_rule_uses_a_document_instance_predicate(self):
        declared = [row for rules in self.rules["profiles"].values() for row in rules]
        self.assertEqual(14, len(declared))
        for rule in declared:
            row = self.contract.get(rule["predicate"])
            self.assertIsNotNone(row, rule["rule_id"])
            self.assertEqual("document_instance", row["layer"], rule["rule_id"])

    def test_every_declared_family_can_ground_the_side_it_is_declared_on(self):
        for profile_id, rules in self.rules["profiles"].items():
            for rule in rules:
                for side, families in (("subject", rule["subject_families"]), ("object", rule["object_families"])):
                    allowed = self.contract[rule["predicate"]]["domain" if side == "subject" else "range"]
                    for family in families:
                        bound = self.bindings.get(family)
                        self.assertIsNotNone(bound, f"{rule['rule_id']}/{side}/{family}")
                        self.assertTrue(set(bound["instance_record_types"]) & allowed,
                                        f"{rule['rule_id']}/{side}/{family} outside predicate endpoint union")

    def test_the_planner_reports_rules_that_cannot_be_grounded_instead_of_inventing_endpoints(self):
        unbound = {"rule_id": "KDT-X", "intent": "x", "predicate": "HAS_FEATURE",
                   "subject_families": [], "object_families": [], "anchor_families": [],
                   "expert_relation_guidance": [], "guidance_layer": "registry_only"}
        result = self.plan([route("T1", "characterization_technique", "XPS")], rules=[unbound])
        self.assertEqual([], result["extraction_tasks"])
        self.assertEqual([{"rule_id": "KDT-X", "canonical_predicate": "HAS_FEATURE",
                           "skip_reason": "RULE_WITHOUT_DECLARED_ENDPOINT_FAMILIES", "scope": self.PROFILE}],
                         [row for row in result["extraction_task_skips"] if row.get("rule_id")])

    def test_a_registry_only_rule_predicate_is_skipped_not_planned(self):
        rule = {"rule_id": "KDT-REG", "intent": "x", "predicate": "MEASURED_BY",
                "subject_families": ["characterization_metric"], "object_families": [],
                "anchor_families": [], "expert_relation_guidance": [], "guidance_layer": "registry_only"}
        loosened = {**self.contract, "MEASURED_BY": {**self.contract["MEASURED_BY"], "layer": "registry_only"}}
        result = etp.plan_extraction_tasks(
            document_id="D1", contract=loosened, bindings=self.bindings,
            catalog_tasks_by_profile={self.PROFILE: []}, routes=[route("T1", "characterization_metric", "X")],
            rules_by_profile={self.PROFILE: [rule]})
        self.assertEqual([], result["extraction_tasks"])
        self.assertIn("RULE_PREDICATE_NOT_DOCUMENT_INSTANCE_LAYER",
                      {row["skip_reason"] for row in result["extraction_task_skips"] if row.get("rule_id")})

    def test_a_family_outside_the_predicate_endpoint_is_reported_not_coerced(self):
        # reaction_performance never instance-binds CharacterizationProcess, so HAS_FEATURE cannot use it.
        rule = {"rule_id": "KDT-BAD", "intent": "x", "predicate": "HAS_FEATURE",
                "subject_families": ["reaction_performance"], "object_families": [], "anchor_families": [],
                "expert_relation_guidance": [], "guidance_layer": "registry_only"}
        result = self.plan([route("T1", "reaction_performance", "conversion")], rules=[rule])
        skips = [row for row in result["extraction_task_skips"] if row.get("rule_id") == "KDT-BAD"]
        self.assertEqual(["RULE_FAMILY_TYPES_OUTSIDE_PREDICATE_ENDPOINT"], [row["skip_reason"] for row in skips])
        self.assertEqual(self.rule_task(result, "KDT-BAD")["task_status"], etp.NOT_GROUNDED)
        self.assertFalse(self.rule_task(result, "KDT-BAD")["prompt_eligible"])

    # --- rule rows are plans with expert provenance, never facts ---

    def test_rule_rows_carry_rule_provenance_and_never_claim_document_fact(self):
        result = self.rule("KDT-CM-01", [route("T1", "characterization_technique", "XPS"),
                                         route("T2", "property", "band_gap")])
        task = self.rule_task(result, "KDT-CM-01")
        self.assertEqual("KNOWLEDGE_DRIVEN_RULE", task["task_kind"])
        self.assertFalse(task["is_document_fact"])
        self.assertFalse(task["expert_catalog_declared"])
        self.assertEqual(["has_feature", "assigned_as", "observed_in"], task["expert_relation_guidance"])
        self.assertEqual("registry_only", task["expert_relation_guidance_layer"])
        self.assertIn("retrieval guidance", task["warning"])
        self.assertIsNone(task["source_relation_id"])

    def test_an_endpoint_type_no_family_can_instance_bind_is_reported_as_a_gap(self):
        result = self.rule("KDT-CM-01", [route("T1", "characterization_technique", "XPS")])
        task = self.rule_task(result, "KDT-CM-01")
        self.assertEqual(etp.GROUNDED_ONE, task["task_status"])
        self.assertIn("OBJECT_RECORD_TYPE_NOT_INSTANCE_BOUNDABLE_FROM_ANY_REGISTRY_FAMILY", task["notes"])
        self.assertEqual([], task["object_candidates"])
        self.assertTrue(task["prompt_eligible"])
        gaps = [row for row in result["knowledge_driven_endpoint_gaps"] if row["rule_id"] == "KDT-CM-01"]
        self.assertEqual([("object", "HAS_FEATURE")], [(row["side"], row["canonical_predicate"]) for row in gaps])
        self.assertIn("CharacterizationFeature", gaps[0]["record_types_without_any_registry_binding"])

    def test_a_declared_family_with_no_route_in_the_document_is_listed_as_absent(self):
        result = self.rule("KDT-CM-03", [route("T1", "characterization_technique", "XPS")])
        task = self.rule_task(result, "KDT-CM-03")
        self.assertEqual(etp.NOT_GROUNDED, task["task_status"])
        self.assertIn("NO_DECLARED_FAMILY_ROUTE_GROUNDS_EITHER_ENDPOINT", task["notes"])
        self.assertIn("property", task["absent_declared_object_families"])
        self.assertIn("catalyst_type", task["absent_declared_subject_families"])

    # --- one edge per document, whether the catalog or a rule reaches it first ---

    def test_a_rule_edge_the_catalog_already_planned_is_deduplicated_with_provenance(self):
        routes = [route("T1", "characterization_technique", "XPS"), route("T2", "property", "band_gap"),
                  route("T3", "catalyst_type", "Cu")]
        catalog_first = etp.plan_extraction_tasks(
            document_id="D1", contract=self.contract, bindings=self.bindings,
            catalog_tasks_by_profile={"other_profile": [{"source_relation_id": "has_property",
                                                         "canonical_predicate": "HAS_PROPERTY",
                                                         "subject_type": "Catalyst", "object_type": "PropertyObservation",
                                                         "mapping_status": "MAPPED", "directionality": "DIRECTED",
                                                         "guardrail": None, "qualifier_handling": None}]},
            routes=routes, rules_by_profile={self.PROFILE: self.rules["profiles"][self.PROFILE]})
        planned = [task for task in catalog_first["extraction_tasks"] if task["canonical_predicate"] == "HAS_PROPERTY"]
        self.assertEqual(1, len(planned), [task.get("rule_id") for task in planned])
        self.assertEqual("other_profile", planned[0]["profile_id"])
        deduped = [row for row in catalog_first["extraction_task_skips"]
                   if row.get("skip_reason") == "RULE_TASK_DUPLICATES_ALREADY_PLANNED_EDGE"]
        self.assertEqual([self.PROFILE], [row["scope"] for row in deduped])
        self.assertEqual("KDT-CM-03", deduped[0]["rule_id"])
        self.assertEqual("other_profile", deduped[0]["duplicate_of_profile"])

    # --- the SS_NMR specialization really is scoped ---

    def test_nmr_anchor_scope_keeps_only_ss_nmr_routes_on_the_anchored_side(self):
        profile_id = "solid_state_nmr_peak_and_assignment"
        routes = [route("T1", "characterization_technique", "SS_NMR", profile_id=profile_id),
                  route("T2", "characterization_technique", "XPS", profile_id=profile_id),
                  route("T3", "characterization_metric", "SS_NMR::chemical_shift", profile_id=profile_id),
                  route("T4", "characterization_metric", "XPS::binding_energy", profile_id=profile_id)]
        result = self.plan(routes, profile_id=profile_id)
        subject_ids = {item["route_task_id"] for item in self.rule_task(result, "KDT-NMR-01")["subject_candidates"]}
        self.assertEqual({"T1"}, subject_ids)
        self.assertEqual(1, self.rule_task(result, "KDT-NMR-01")["scope_filtered_subject_route_count"])
        metric_ids = {item["route_task_id"] for item in self.rule_task(result, "KDT-NMR-02")["subject_candidates"]}
        self.assertEqual({"T3"}, metric_ids)
        # The assignment target is a mechanism term, so the technique anchor must not gate it away.
        assigned = self.rule_task(result, "KDT-NMR-03")
        self.assertEqual([], assigned["subject_candidates"])
        self.assertEqual(0, assigned["scope_filtered_object_route_count"])

    def test_nmr_scope_never_leaks_a_non_nmr_technique_into_the_peak_rule(self):
        profile_id = "solid_state_nmr_peak_and_assignment"
        result = self.plan([route("T1", "characterization_technique", "XPS", profile_id=profile_id)],
                           profile_id=profile_id)
        for rule_id in ("KDT-NMR-01", "KDT-NMR-02"):
            task = self.rule_task(result, rule_id)
            self.assertEqual(etp.NOT_GROUNDED, task["task_status"], rule_id)
            self.assertFalse(task["prompt_eligible"], rule_id)
            self.assertEqual([], task["subject_candidates"], rule_id)

    # --- accounting stays honest ---

    def test_summary_splits_catalog_and_rule_tasks_and_is_recomputable(self):
        routes = [route("T1", "characterization_technique", "XPS"), route("T2", "property", "band_gap"),
                  route("T3", "catalyst_type", "Cu"), route("T4", "reaction_performance", "conversion")]
        result = self.plan(routes)
        summary = result["extraction_task_summary"]
        rule_rows = [task for task in result["extraction_tasks"] if task.get("task_kind") == "KNOWLEDGE_DRIVEN_RULE"]
        self.assertEqual(len(rule_rows), summary["knowledge_driven_task_count"])
        self.assertEqual(len(result["extraction_tasks"]) - len(rule_rows), summary["catalog_planned_task_count"])
        self.assertEqual(summary["task_count"], len(result["extraction_tasks"]))
        self.assertEqual(summary["knowledge_driven_prompt_eligible_count"],
                         sum(1 for task in rule_rows if task["prompt_eligible"]))
        self.assertEqual(sum(summary["skip_reason_counts"].values()), summary["skip_count"])
        self.assertEqual(summary["knowledge_driven_skip_count"],
                         sum(1 for row in result["extraction_task_skips"] if row.get("rule_id")))

    def test_rules_without_runtime_declaration_leave_the_catalog_plan_untouched(self):
        routes = [route("T1", "catalyst_type", "Cu"), route("T2", "support", "TiO2")]
        tasks, skipped = catalog_for(["contains", "supported_on"], self.crosswalk, self.PROFILE)
        baseline = etp.plan_extraction_tasks(document_id="D1", contract=self.contract, bindings=self.bindings,
                                             catalog_tasks_by_profile={self.PROFILE: tasks}, routes=routes,
                                             catalog_skipped_by_profile={self.PROFILE: skipped})
        with_empty_rules = etp.plan_extraction_tasks(document_id="D1", contract=self.contract, bindings=self.bindings,
                                                     catalog_tasks_by_profile={self.PROFILE: tasks}, routes=routes,
                                                     catalog_skipped_by_profile={self.PROFILE: skipped},
                                                     rules_by_profile={self.PROFILE: []})
        self.assertEqual(baseline["extraction_tasks"], with_empty_rules["extraction_tasks"])
        self.assertEqual([], [row for row in with_empty_rules["extraction_task_skips"] if row.get("rule_id")])
        self.assertEqual("0.4.0-candidate", self.runtime["runtime_registry"]["version"])

    def test_rules_do_not_reach_the_cue_reconciliation_evidence(self):
        result = self.rule("KDT-CM-01", [route("T1", "characterization_technique", "XPS")])
        recon = etp.reconcile_relation_cues([], result["extraction_tasks"])
        self.assertEqual(0, recon["planned_source_relation_count"])
        self.assertEqual([], [row for row in recon["rows"] if row["source_relation_id"] is None])

    def test_the_rules_were_not_made_to_work_by_editing_the_contract(self):
        source_ids = [row["source_id"] for row in self.crosswalk]
        self.assertEqual(21, len(source_ids))
        self.assertNotIn("has_metric", source_ids)
        for source_id in ("measured_by", "cross_validated_by"):
            row = next(item for item in self.crosswalk if item["source_id"] == source_id)
            self.assertEqual("registry_only", row["record_layer"], source_id)
        self.assertNotIn("relation_catalog_refs", self.runtime["knowledge_driven_task_planning"])
        for profile in self.runtime["extraction_profiles"]:
            self.assertNotIn("HAS_FEATURE", [ref.upper() for ref in profile.get("relation_catalog_refs") or []])


if __name__ == "__main__":
    unittest.main(verbosity=2)
