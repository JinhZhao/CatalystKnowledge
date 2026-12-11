from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(REPO / "src"))

import schema_prompt_compiler as compiler
from pilot_llm_workflow import build_messages, html_chunk_status_counts, validate_payload


SCHEMA_PATH = REPO / "proposed_schemas" / "catalysis_expert_feedback_schema_v0_4.yaml"
RUNTIME_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_runtime_v0_4.yaml"
TERMS_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_candidate_v0_2.jsonl"
CROSSWALK_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_predicate_crosswalk_v0_3.yaml"


def resources():
    import yaml

    schema, runtime, _ = compiler.load_schema_and_runtime(SCHEMA_PATH, RUNTIME_PATH)
    schema["_supported_record_types"] = sorted(schema["_compiled_record_types"])
    schema["_profile_record_types"] = {p["profile_id"]: p["candidate_record_types"] for p in runtime["extraction_profiles"]}
    terms = [json.loads(line) for line in TERMS_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    term_index = {(t["registry_id"], t["term_id"]): t for t in terms}
    crosswalk = yaml.safe_load(CROSSWALK_PATH.read_text(encoding="utf-8"))["crosswalk"]["rows"]
    return schema, runtime, term_index, crosswalk


def valid_payload():
    return {
        "document_id": "DOC-TEST", "profile_id": "characterization_measurement",
        "records": [
            {"record_id": "P1", "document_id": "DOC-TEST", "record_type": "CharacterizationProcess",
             "surface_form": "XRD", "canonical_label": "X-ray diffraction", "vocabulary_ref": None,
             "mapping_status": "UNMAPPED_CANDIDATE", "information_status": "REPORTED", "origin": "AUTHOR_STATED",
             "provenance": {"schema_version": "0.4.1-candidate"}, "fields": {},
             "source_anchors": [{"document_id": "DOC-TEST", "element_id": "E1", "element_type": "PARAGRAPH"}]},
            {"record_id": "F1", "document_id": "DOC-TEST", "record_type": "CharacterizationFeature",
             "surface_form": "peak at 2theta", "canonical_label": None, "vocabulary_ref": None,
             "mapping_status": "NOT_APPLICABLE", "information_status": "REPORTED", "origin": "DIRECT_OBSERVATION",
             "provenance": {"schema_version": "0.4.1-candidate"}, "fields": {},
             "source_anchors": [{"document_id": "DOC-TEST", "element_id": "E1", "element_type": "PARAGRAPH"}]},
        ],
        "relations": [{"relation_id": "R1", "document_id": "DOC-TEST", "subject_ref": "P1", "predicate": "HAS_FEATURE",
                       "object_ref": "F1", "mapping_status": "EXACT", "directionality": "DIRECTED", "qualifiers": {},
                       "origin": "AUTHOR_STATED", "information_status": "REPORTED",
                       "source_anchors": [{"document_id": "DOC-TEST", "element_id": "E1", "element_type": "PARAGRAPH"}]}],
        "unresolved": [], "warnings": [],
    }


class P5S01ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema, cls.runtime, cls.term_index, cls.crosswalk = resources()

    def validate(self, payload):
        return validate_payload(payload, {"E1"}, "DOC-TEST", "characterization_measurement", self.schema)

    def test_registry_count_and_family_inventory(self):
        self.assertEqual(len(self.term_index), 1291)
        self.assertEqual(len(self.runtime["extraction_profiles"]), 5)

    def test_prompt_contract_separates_status_namespaces(self):
        contract = compiler.compile_profile_contract(
            schema=self.schema, runtime=self.runtime, profile="characterization_measurement",
            tasks=[{"vocabulary_ref": {"registry_id": "characterization_technique", "term_id": "SS_NMR"}, "term_match_status": "EXACT_MATCH", "surface_forms": ["SS NMR"]}],
            relations=[], term_index=self.term_index, crosswalk=self.crosswalk,
        )
        prompt = compiler.compile_system_prompt(self.schema, contract)
        self.assertIn("EXACT_MATCH", contract["record_mapping_status_values"])
        self.assertIn("UNRESOLVED_EXTERNAL_TARGET", contract["relation_mapping_status_values"])
        self.assertNotIn("EXACT_MATCH", contract["relation_mapping_status_values"])
        self.assertEqual(contract["expert_knowledge_for_hits"][0]["term_match_status"], "EXACT_MATCH")
        self.assertTrue(all("mapping_status" not in row for row in contract["expert_relation_mappings"]))
        self.assertIn("must never be copied", prompt)
        messages = build_messages({"document_id": "DOC-TEST"}, "characterization_measurement", [], [], [], "0.4.1-candidate", contract)
        self.assertIn("term_match_status", messages[0].content)
        self.assertNotIn("mark AMBIGUOUS or UNMAPPED_CANDIDATE", messages[0].content)
        self.assertIn('"records":[{', messages[0].content)
        self.assertIn("UNRESOLVED_EXTERNAL_TARGET", messages[1].content)

    def test_compiler_injects_only_profile_types_and_field_enum_definitions(self):
        contract = compiler.compile_profile_contract(
            schema=self.schema, runtime=self.runtime, profile="characterization_measurement",
            tasks=[], relations=[], term_index=self.term_index, crosswalk=self.crosswalk,
        )
        self.assertLess(len(contract["candidate_record_types"]), len(self.schema["_compiled_record_types"]))
        self.assertIn("feature_kind", contract["record_type_fields"]["CharacterizationFeature"]["fields"])
        self.assertIn("DIFFRACTION_REFLECTION", contract["record_type_fields"]["CharacterizationFeature"]["fields"]["feature_kind"]["values"])

    def test_hit_loads_only_scoped_characterization_metrics(self):
        contract = compiler.compile_profile_contract(
            schema=self.schema, runtime=self.runtime, profile="characterization_measurement",
            tasks=[{"vocabulary_ref": {"registry_id": "characterization_technique", "term_id": "SS_NMR"}, "term_match_status": "EXACT_MATCH", "surface_forms": ["SS NMR"]}],
            relations=[], term_index=self.term_index, crosswalk=self.crosswalk,
        )
        loaded = contract["expert_knowledge_for_hits"]
        self.assertTrue(any(row.get("term_id", "").startswith("SS_NMR::") for row in loaded))
        self.assertFalse(any(row.get("term_id", "").startswith("XRD::") for row in loaded))
        self.assertLess(len(loaded), 10)

    def test_unknown_term_keeps_raw_form_as_open_candidate(self):
        contract = compiler.compile_profile_contract(
            schema=self.schema, runtime=self.runtime, profile="characterization_measurement",
            tasks=[{"vocabulary_ref": None, "route_task_id": "open-1", "term_match_status": "UNMAPPED_CANDIDATE", "surface_forms": ["novel spectroscopy"]}],
            relations=[], term_index=self.term_index, crosswalk=self.crosswalk,
        )
        candidate = contract["expert_knowledge_for_hits"][0]
        self.assertTrue(candidate["provisional"])
        self.assertEqual(candidate["surface_forms"], ["novel spectroscopy"])

    def test_valid_record_and_relation_contract(self):
        self.assertEqual(self.validate(valid_payload()), [])

    def test_mutation_record_enum_is_rejected(self):
        data = valid_payload()
        data["records"][0]["mapping_status"] = "EXACT"
        self.assertIn("record[0]_invalid_mapping_status", self.validate(data))

    def test_mutation_relation_enum_is_rejected(self):
        data = valid_payload()
        data["relations"][0]["mapping_status"] = "EXACT_MATCH"
        self.assertIn("relation[0]_invalid_mapping_status", self.validate(data))

    def test_mutation_typed_field_enum_is_rejected(self):
        data = valid_payload()
        data["records"][1]["fields"]["feature_kind"] = "NOT_A_SCHEMA_FEATURE"
        self.assertTrue(any("field_feature_kind_invalid_enum_value" in error for error in self.validate(data)))

    def test_mutation_predicate_domain_and_range_are_rejected(self):
        data = valid_payload()
        data["relations"][0]["subject_ref"], data["relations"][0]["object_ref"] = "F1", "P1"
        errors = self.validate(data)
        self.assertTrue(any("type_mismatch" in error for error in errors))

    def test_mutation_wrong_source_and_missing_evidence_are_rejected(self):
        data = valid_payload()
        data["records"][0]["source_anchors"][0]["element_id"] = "OUTSIDE"
        data["relations"][0]["source_anchors"] = []
        errors = self.validate(data)
        self.assertTrue(any("unknown_element_id" in error for error in errors))
        self.assertIn("relation[0]_missing_source_anchor", errors)

    def test_registry_only_predicate_cannot_be_emitted_as_paper_fact(self):
        data = valid_payload()
        data["relations"][0]["predicate"] = "HAS_METRIC"
        errors = self.validate(data)
        self.assertTrue(any("registry_only_predicate_not_document_fact" in error for error in errors))

    def test_unmapped_instance_requires_original_surface(self):
        data = valid_payload()
        data["records"][0]["surface_form"] = None
        self.assertIn("record[0]_unmapped_candidate_missing_surface_form", self.validate(data))

    def test_html_does_not_count_schema_invalid_chunks_as_valid(self):
        counts = html_chunk_status_counts({"planned": 10, "VALID": 3, "NEEDS_REVIEW": 4, "LLM_CALL_FAILED": 2, "NOT_RUN": 1})
        self.assertEqual(counts, {"schema_valid": 3, "schema_invalid": 4, "call_failed": 2, "not_run": 1})


if __name__ == "__main__":
    unittest.main()
