"""Deterministic + mutation tests for S02.4 targeted evidence localization.

Every assertion pins a behaviour the LLM stage depends on: offsets are re-verified against the IR
text, a missing endpoint is searched only with registry surface forms that the schema binds to that
endpoint's record type, evidence kinds include table/figure elements, and located evidence is
labelled as retrieval support that is never a document fact. Mutation tests prove each mechanism is
load-bearing and that removing input degrades the status instead of fabricating evidence.
"""

from __future__ import annotations

import copy
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TOOLS))

import yaml  # noqa: E402

import targeted_evidence_locator as tel  # noqa: E402

SCHEMA_PATH = REPO / "proposed_schemas" / "catalysis_expert_feedback_schema_v0_4.yaml"
REGISTRY_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_candidate_v0_2.jsonl"

PARA_TEXT = "The Pt/Al2O3 catalyst was prepared by impregnation of alumina and dried overnight."
TABLE_TEXT = "Sample | Pt loading | Reference\nPt/Al2O3 | 1.0 wt% | [15]"
CELL_TEXT = "1.0 wt%"
FIGURE_TEXT = "Figure 3. CO conversion measured over Pt/Al2O3."


def element(eid, kind, text, page=1):
    return {"element_id": eid, "element_type": kind, "text": text, "page": page,
            "source_anchor": {"element_id": eid, "locator": f"page {page} {kind.lower()}"}}


IR = {"document_id": "D1", "parent_document_id": None, "elements": [
    element("E1", "PARAGRAPH", PARA_TEXT),
    element("E2", "TABLE", TABLE_TEXT, 3),
    element("E3", "TABLE_CELL", CELL_TEXT, 3),
    element("E4", "FIGURE", FIGURE_TEXT, 4),
]}

SYNTH_SCHEMA = {"registry_instance_bindings": [
    {"registry_family": "catalyst_type", "instance_record_type": "Catalyst"},
    {"registry_family": "catalyst_type_metric", "instance_record_type": "Catalyst|CatalystSample"},
    {"registry_family": "component_category", "instance_record_type": "CatalystComponent"},
]}

TERMS = [
    {"registry_id": "catalyst_type", "registry_family": "catalyst_type", "term_id": "T_PT",
     "canonical_label": {"en": "Pt/Al2O3", "zh": "氧化铝负载铂"}, "original_label": "Pt/Alumina",
     "aliases": [{"value": "Pt/Al2O3", "language": "en"}, {"value": "1 wt% Pt/Al2O3", "language": "en"}]},
    {"registry_id": "catalyst_type_metric", "registry_family": "catalyst_type_metric", "term_id": "T_LOAD",
     "canonical_label": {"en": "1.0 wt%"}, "aliases": []},
    {"registry_id": "component_category", "registry_family": "component_category", "term_id": "T_SUP",
     "canonical_label": "alumina", "aliases": ["Al2O3 support"]},
    # Not bound to any instance record type by the schema, so it must never supply search forms.
    {"registry_id": "reaction_performance", "registry_family": "reaction_performance", "term_id": "T_CONV",
     "canonical_label": {"en": "CO conversion"}, "aliases": [{"value": "conversion"}]},
]


def route(task_id, family, term_id, mentions):
    return {"route_task_id": task_id, "registry_family": family, "profile_id": "composition_preparation",
            "vocabulary_ref": {"registry_id": family, "term_id": term_id}, "mentions": mentions}


def mention(eid, form, text, *, shift=0):
    start = text.index(form) + shift
    return {"surface_form": form, "source_start": start, "source_end": start + len(form),
            "source_anchor": {"element_id": eid}}


def cand(route_id):
    return {"route_task_id": route_id, "registry_family": "catalyst_type",
            "registry_id": "catalyst_type", "term_id": "T_PT", "profile_id": "composition_preparation"}


def task(task_id, predicate, *, subject=(), object_=(), domain=("Catalyst",), rng=("CatalystComponent",),
         status="GROUNDED_BOTH_ENDPOINTS_CANDIDATE", eligible=True):
    return {"task_id": task_id, "canonical_predicate": predicate, "source_relation_id": f"SRC-{task_id}",
            "profile_id": "composition_preparation", "task_status": status, "prompt_eligible": eligible,
            "subject_candidates": list(subject), "object_candidates": list(object_),
            "schema_domain": list(domain), "schema_range": list(rng)}


BOTH_ENDPOINT_TASK = task("D1-ET0001", "COMPOSED_OF", subject=[cand("R1")], object_=[cand("R2")])
PLAN = {
    "document_id": "D1",
    "parent_document_id": None,
    "routes": [
        route("R1", "catalyst_type", "T_PT", [mention("E1", "Pt/Al2O3", PARA_TEXT)]),
        route("R2", "component_category", "T_SUP", [mention("E1", "alumina", PARA_TEXT),
                                                    mention("E3", "1.0 wt%", CELL_TEXT)]),
    ],
    "extraction_task_plan": {"extraction_tasks": [
        BOTH_ENDPOINT_TASK,
        task("D1-ET0002", "PREPARED_BY", subject=[cand("R1")], domain=("Catalyst",), rng=("PreparationMethod",),
             status="ONE_ENDPOINT_CANDIDATE_GROUNDED"),
        task("D1-ET0003", "REPORTED_AT", eligible=False, domain=("Catalyst",), rng=("ReactionCondition",)),
    ]},
}

ALIAS_INDEX = {
    "Catalyst": [{"form": "Pt/Al2O3", "registry_family": "catalyst_type", "registry_id": "catalyst_type", "term_id": "T_PT"}],
    "CatalystComponent": [{"form": "1.0 wt%", "registry_family": "component_category", "registry_id": "component_category", "term_id": "T_SUP"}],
    "PreparationMethod": [{"form": "impregnation", "registry_family": "preparation_method", "registry_id": "preparation_method", "term_id": "T_IMPEGN"}],
}


def elements():
    return tel.element_index(IR)


class S04AliasIndexTests(unittest.TestCase):
    def test_forms_come_only_from_bound_record_types(self):
        index = tel.build_endpoint_alias_index(SYNTH_SCHEMA, TERMS)
        self.assertEqual({"Catalyst", "CatalystSample", "CatalystComponent"}, set(index))
        joined = {row["form"] for bucket in index.values() for row in bucket}
        self.assertNotIn("CO conversion", joined)
        self.assertNotIn("conversion", joined)

    def test_union_binding_reaches_both_record_types(self):
        index = tel.build_endpoint_alias_index(SYNTH_SCHEMA, TERMS)
        self.assertIn("1.0 wt%", {row["form"] for row in index["Catalyst"]})
        self.assertIn("1.0 wt%", {row["form"] for row in index["CatalystSample"]})

    def test_labels_original_label_and_aliases_all_become_forms(self):
        index = tel.build_endpoint_alias_index(SYNTH_SCHEMA, TERMS)
        forms = {row["form"] for row in index["CatalystComponent"]}
        self.assertIn("alumina", forms)
        self.assertIn("Al2O3 support", forms)

    def test_forms_are_case_insensitively_deduplicated_and_longest_first(self):
        index = tel.build_endpoint_alias_index(SYNTH_SCHEMA, TERMS)
        bucket = index["Catalyst"]
        forms = [row["form"] for row in bucket]
        self.assertEqual(len(forms), len({form.lower() for form in forms}), f"duplicate forms: {forms}")
        lengths = [len(form) for form in forms]
        self.assertEqual(lengths, sorted(lengths, reverse=True), f"not longest-first: {forms}")

    def test_limit_bounds_every_bucket(self):
        index = tel.build_endpoint_alias_index(SYNTH_SCHEMA, TERMS, limit=1)
        for record_type, bucket in index.items():
            self.assertLessEqual(len(bucket), 1, record_type)

    def test_empty_bindings_yield_no_search_forms(self):
        self.assertEqual({}, tel.build_endpoint_alias_index({"registry_instance_bindings": []}, TERMS))
        self.assertEqual({}, tel.build_endpoint_alias_index({}, TERMS))

    def test_real_schema_and_registry_bind_record_types_without_inventing_families(self):
        schema = yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))
        terms = [json.loads(line) for line in REGISTRY_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
        index = tel.build_endpoint_alias_index(schema, terms)
        bound = {}
        for row in schema["registry_instance_bindings"]:
            for record_type in tel.split_types(row.get("instance_record_type")):
                bound.setdefault(record_type, set()).add(row["registry_family"])
        self.assertTrue(set(index) <= set(bound))
        for record_type, bucket in index.items():
            self.assertTrue(bucket, record_type)
            for entry in bucket:
                self.assertIn(entry["registry_family"], bound[record_type])
                self.assertTrue(entry["form"].strip())
        self.assertGreater(len(index["Catalyst"]), 0)


class S04EndpointEvidenceTests(unittest.TestCase):
    def test_verified_offsets_reproduce_the_surface_form(self):
        rows, in_chunk = tel.endpoint_evidence(PLAN["routes"][0], elements(), {"E1"})
        self.assertTrue(in_chunk)
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertTrue(row["verified_verbatim"])
        self.assertEqual("Pt/Al2O3", row["verbatim_quote"])
        self.assertEqual("PARAGRAPH", row["element_type"])
        self.assertEqual("page 1 paragraph", row["locator"])

    def test_bad_offsets_are_repaired_by_literal_search_not_trusted(self):
        broken = copy.deepcopy(PLAN["routes"][0])
        broken["mentions"][0]["source_start"] += 5
        broken["mentions"][0]["source_end"] += 5
        rows, _ = tel.endpoint_evidence(broken, elements(), {"E1"})
        self.assertEqual(1, len(rows))
        row = rows[0]
        self.assertTrue(row["verified_verbatim"], "repaired offsets must re-verify against element text")
        self.assertEqual(PARA_TEXT.index("Pt/Al2O3"), row["offset"][0])

    def test_unfindable_surface_form_degrades_instead_of_fabricating_a_quote(self):
        orphan = route("R9", "characterization_technique", "T_XPS",
                       [{"surface_form": "HR-TEM", "source_start": 4, "source_end": 9,
                         "source_anchor": {"element_id": "E1"}}])
        rows, in_chunk = tel.endpoint_evidence(orphan, elements(), {"E1"})
        self.assertEqual(1, len(rows))
        self.assertFalse(rows[0]["verified_verbatim"])
        self.assertEqual("", rows[0]["verbatim_quote"])
        self.assertEqual([None, None], rows[0]["offset"])
        self.assertTrue(in_chunk, "element membership is independent of verbatim verification")

    def test_missing_element_reference_yields_no_rows(self):
        ghost = route("R8", "catalyst_type", "T_PT", [{"surface_form": "Pt", "source_anchor": {"element_id": "NOPE"}}])
        self.assertEqual(([], False), tel.endpoint_evidence(ghost, elements(), {"E1"}))

    def test_context_is_a_bounded_substring_of_the_element_text(self):
        rows, _ = tel.endpoint_evidence(PLAN["routes"][0], elements(), {"E1"})
        row = rows[0]
        self.assertTrue(row["context"])
        self.assertIn(row["verbatim_quote"], row["context"])
        self.assertIn(row["context"], PARA_TEXT)

    def test_only_evidence_inside_the_chunk_counts_as_in_chunk(self):
        rows, in_chunk = tel.endpoint_evidence(PLAN["routes"][1], elements(), {"E1"})
        self.assertEqual({"E1", "E3"}, {row["element_id"] for row in rows})
        self.assertTrue(in_chunk)
        _, outside = tel.endpoint_evidence(PLAN["routes"][1], elements(), {"E9"})
        self.assertFalse(outside)


class S04MissingEndpointSearchTests(unittest.TestCase):
    def test_subject_role_probes_schema_domain_types_only(self):
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("Catalyst",), rng=("PreparationMethod",)),
                                            elements(), ALIAS_INDEX, chunk_element_ids={"E4"})
        self.assertEqual(["Catalyst"], found["expected_record_types"])
        self.assertEqual(1, found["registry_surface_forms_probed"])
        self.assertTrue(found["located"])
        self.assertEqual({"E1", "E2", "E4"}, {row["element_id"] for row in found["evidence"]})

    def test_object_role_probes_schema_range_types_only(self):
        found = tel.search_missing_endpoint("object", task("T", "X", domain=("Catalyst",), rng=("PreparationMethod",)),
                                            elements(), ALIAS_INDEX, chunk_element_ids={"E1"})
        self.assertEqual(["PreparationMethod"], found["expected_record_types"])
        self.assertEqual(["E1"], [row["element_id"] for row in found["evidence"]])
        self.assertTrue(found["located_in_chunk"])

    def test_element_kinds_are_ordered_table_cell_first(self):
        index = {"CatalystComponent": [{"form": "1.0 wt%", "registry_family": "component_category",
                                        "registry_id": "component_category", "term_id": "T_SUP"}]}
        found = tel.search_missing_endpoint("object", task("T", "X", rng=("CatalystComponent",)),
                                           elements(), index, chunk_element_ids={"E2"})
        self.assertEqual(["TABLE_CELL", "TABLE"], found["located_element_types"])

    def test_hit_limit_is_enforced(self):
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("Catalyst",)),
                                           elements(), ALIAS_INDEX, chunk_element_ids=set(), limit=1)
        self.assertEqual(1, len(found["evidence"]))

    def test_located_rows_carry_registry_provenance_and_verified_quotes(self):
        index = elements()
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("Catalyst",)),
                                           index, ALIAS_INDEX, chunk_element_ids={"E1"})
        self.assertTrue(found["evidence"])
        for row in found["evidence"]:
            self.assertTrue(row["verified_verbatim"])
            self.assertIn(row["verbatim_quote"], index[row["element_id"]]["text"])
            self.assertEqual("catalyst_type:T_PT", row["registry_term"])
            self.assertEqual("catalyst_type", row["registry_family"])

    def test_no_bound_forms_produces_an_explicit_empty_search(self):
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("GhostType",)),
                                           elements(), ALIAS_INDEX, chunk_element_ids=set())
        self.assertEqual(0, found["registry_surface_forms_probed"])
        self.assertFalse(found["located"])
        self.assertEqual([], found["evidence"])

    def test_mutating_the_alias_index_away_removes_located_evidence(self):
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("Catalyst",)),
                                           elements(), {}, chunk_element_ids={"E1"})
        self.assertEqual((False, 0, []), (found["located"], found["registry_surface_forms_probed"], found["evidence"]))


class S04TaskStatusTests(unittest.TestCase):
    def locate(self, row, *, chunk=None, alias=None):
        return tel.locate_task_evidence(row, routes_by_id={r["route_task_id"]: r for r in PLAN["routes"]},
                                       elements=elements(),
                                       chunk_element_ids={"E1", "E3"} if chunk is None else chunk,
                                       alias_index=ALIAS_INDEX if alias is None else alias)

    def test_both_endpoints_in_chunk_is_complete(self):
        self.assertEqual(tel.EVIDENCE_STATUS_COMPLETE, self.locate(BOTH_ENDPOINT_TASK)["evidence_status"])

    def test_grounding_only_outside_the_chunk_is_reported_as_outside(self):
        row = self.locate(BOTH_ENDPOINT_TASK, chunk={"E9"})
        self.assertEqual(tel.EVIDENCE_STATUS_OUTSIDE_CHUNK, row["evidence_status"])
        self.assertEqual(3, row["evidence_row_count"])

    def test_missing_endpoint_found_in_the_chunk_is_reported_as_sibling_scope(self):
        row = self.locate(PLAN["extraction_task_plan"]["extraction_tasks"][1], chunk={"E1", "E3"})
        self.assertEqual(tel.EVIDENCE_STATUS_SIBLING, row["evidence_status"])
        self.assertEqual(["object"], row["missing_endpoint_roles"])
        self.assertEqual(["E1"], [hit["element_id"] for search in row["missing_endpoint_search"] for hit in search["evidence"]])

    def test_missing_endpoint_found_only_elsewhere_is_outside_chunk(self):
        row = self.locate(PLAN["extraction_task_plan"]["extraction_tasks"][1], chunk={"E2"})
        self.assertEqual(tel.EVIDENCE_STATUS_OUTSIDE_CHUNK, row["evidence_status"])

    def test_ungrounded_task_with_no_candidates_stays_not_grounded(self):
        row = self.locate(task("D1-ET0004", "USES_TECHNIQUE", domain=("Catalyst",), rng=("CharacterizationTechnique",),
                               status="NOT_GROUNDED_IN_DOCUMENT", eligible=False), chunk={"E1"}, alias={})
        self.assertEqual(tel.EVIDENCE_STATUS_NOT_GROUNDED, row["evidence_status"])
        self.assertEqual(([], []), (row["subject_evidence"], row["object_evidence"]))
        self.assertEqual(["subject", "object"], row["missing_endpoint_roles"])
        self.assertEqual(0, row["evidence_row_count"])
        for search in row["missing_endpoint_search"]:
            self.assertEqual(0, search["registry_surface_forms_probed"])
            self.assertFalse(search["located"])

    def test_candidate_pointing_at_an_unknown_route_never_invents_evidence(self):
        row = self.locate(task("D1-ET0005", "COMPOSED_OF", subject=[cand("GHOST")], object_=[cand("GHOST2")]), chunk={"E1"})
        self.assertEqual(tel.EVIDENCE_STATUS_NOT_GROUNDED, row["evidence_status"])
        self.assertEqual(0, row["evidence_row_count"])

    def test_endpoint_rows_are_capped_but_counts_use_the_full_row_set(self):
        many = route("R7", "component_category", "T_SUP", [mention("E1", "alumina", PARA_TEXT)] * 9)
        plan = {"routes": [many], "extraction_task_plan": {"extraction_tasks": [
            task("D1-ET0006", "COMPOSED_OF", subject=[cand("R7")], object_=[cand("R7")])]}}
        row = tel.locate_task_evidence(plan["extraction_task_plan"]["extraction_tasks"][0],
                                      routes_by_id={"R7": many}, elements=elements(),
                                      chunk_element_ids={"E1"}, alias_index=ALIAS_INDEX)
        self.assertEqual(6, len(row["subject_evidence"]))
        self.assertEqual(18, row["evidence_row_count"])

    def test_table_and_figure_element_kinds_are_surfaced_for_review(self):
        mixed = route("R6", "catalyst_type", "T_PT", [mention("E2", "Pt/Al2O3", TABLE_TEXT),
                                                      mention("E4", "Pt/Al2O3", FIGURE_TEXT)])
        row = tel.locate_task_evidence(task("D1-ET0007", "COMPOSED_OF", subject=[cand("R6")], object_=[cand("R6")]),
                                      routes_by_id={"R6": mixed}, elements=elements(),
                                      chunk_element_ids={"E2", "E4"}, alias_index=ALIAS_INDEX)
        self.assertEqual(["FIGURE", "TABLE"], row["table_or_figure_evidence"])
        self.assertEqual(["E2", "E4"], row["anchor_element_ids"])

    def test_every_row_declares_itself_retrieval_support_not_a_document_fact(self):
        row = self.locate(BOTH_ENDPOINT_TASK)
        self.assertFalse(row["is_document_fact"])
        self.assertEqual("D1-ET0001", row["task_id"])
        self.assertEqual("SRC-D1-ET0001", row["source_relation_id"])
        self.assertEqual("COMPOSED_OF", row["canonical_predicate"])


class S04DocumentReportTests(unittest.TestCase):
    def setUp(self):
        self.report = tel.locate_document_evidence(PLAN, IR, alias_index=ALIAS_INDEX)

    def test_only_prompt_eligible_tasks_are_in_scope(self):
        self.assertEqual(2, self.report["tasks_in_scope"])
        self.assertEqual({"D1-ET0001", "D1-ET0002"}, {row["task_id"] for row in self.report["tasks"]})

    def test_status_counts_partition_the_in_scope_tasks(self):
        self.assertEqual(sum(self.report["status_counts"].values()), self.report["tasks_in_scope"])

    def test_document_totals_are_recomputable_from_task_rows(self):
        self.assertEqual(sum(row["evidence_row_count"] for row in self.report["tasks"]), self.report["evidence_rows_total"])
        self.assertEqual(sum(row["verified_evidence_count"] for row in self.report["tasks"]),
                         self.report["evidence_rows_verified_verbatim"])
        self.assertEqual(self.report["evidence_rows_total"] - self.report["evidence_rows_verified_verbatim"],
                         self.report["evidence_rows_unverified"])

    def test_whole_document_scope_puts_every_element_in_scope(self):
        self.assertEqual(len(IR["elements"]), self.report["chunk_element_count"])
        self.assertEqual(self.report["elements_indexed"], len(IR["elements"]))
        self.assertEqual(0, self.report["evidence_rows_unverified"])
        self.assertEqual(1, self.report["status_counts"][tel.EVIDENCE_STATUS_COMPLETE])
        self.assertEqual(1, self.report["status_counts"][tel.EVIDENCE_STATUS_SIBLING])

    def test_displayed_arrays_never_exceed_the_task_counts(self):
        for row in self.report["tasks"]:
            raw = row["subject_evidence"] + row["object_evidence"] + [
                hit for search in row["missing_endpoint_search"] for hit in search["evidence"]]
            self.assertLessEqual(len(raw), row["evidence_row_count"])
            self.assertLessEqual(sum(1 for item in raw if item["verified_verbatim"]), row["verified_evidence_count"])
            self.assertEqual(row["evidence_row_count"],
                             row["verified_evidence_count"] + row["unverified_evidence_count"])
            self.assertEqual(len(raw), row["evidence_row_count"], "display cap must not trigger in this fixture")

    def test_no_llm_calls_and_support_is_labelled(self):
        self.assertFalse(self.report["llm_called"])
        self.assertTrue(self.report["notes"])
        for row in self.report["tasks"]:
            self.assertFalse(row["is_document_fact"])

    def test_mutated_element_text_downgrades_verified_evidence(self):
        baseline = {row["task_id"]: row for row in self.report["tasks"]}["D1-ET0001"]
        self.assertEqual(3, baseline["verified_evidence_count"])
        self.assertEqual(0, baseline["unverified_evidence_count"])
        tampered = copy.deepcopy(IR)
        tampered["elements"][0]["text"] = PARA_TEXT.replace("Pt/Al2O3", "Pd/Al2O3").replace("alumina", "silica")
        report = tel.locate_document_evidence(PLAN, tampered, alias_index=ALIAS_INDEX)
        first = {row["task_id"]: row for row in report["tasks"]}["D1-ET0001"]
        self.assertEqual(2, first["unverified_evidence_count"])
        self.assertEqual(1, first["verified_evidence_count"])
        self.assertLess(first["verified_evidence_count"], baseline["verified_evidence_count"])
        self.assertEqual(3, report["evidence_rows_unverified"])
        self.assertEqual(sum(row["unverified_evidence_count"] for row in report["tasks"]),
                         report["evidence_rows_unverified"])
        self.assertEqual(0, self.report["evidence_rows_unverified"])

    def test_empty_alias_index_downgrades_status_without_renaming_evidence(self):
        report = tel.locate_document_evidence(PLAN, IR, alias_index={})
        rows = {row["task_id"]: row for row in report["tasks"]}
        self.assertEqual(tel.EVIDENCE_STATUS_NOT_GROUNDED, rows["D1-ET0002"]["evidence_status"])
        self.assertEqual(tel.EVIDENCE_STATUS_COMPLETE, rows["D1-ET0001"]["evidence_status"],
                         "already grounded endpoints must not lose their evidence")


class S04CompactReportTests(unittest.TestCase):
    def setUp(self):
        self.report = tel.locate_document_evidence(PLAN, IR, alias_index=ALIAS_INDEX)
        self.compact = tel.compact_evidence_report(self.report)

    def test_context_blobs_are_dropped_but_counts_survive(self):
        source_keys = set(self.report["tasks"][0])
        self.assertTrue(any("context" in row for task in self.report["tasks"] for row in task["subject_evidence"]))
        self.assertFalse({"subject_evidence", "object_evidence", "missing_endpoint_search"} & set(self.compact["tasks"][0]))
        for full, small in zip(self.report["tasks"], self.compact["tasks"]):
            self.assertEqual(full["evidence_status"], small["evidence_status"])
            self.assertEqual(full["anchor_element_ids"], small["anchor_element_ids"])
            self.assertEqual(full["evidence_row_count"], small["evidence_row_count"])
            self.assertEqual(full["verified_evidence_count"], small["verified_evidence_count"])
            self.assertFalse(small["is_document_fact"])
        self.assertTrue(source_keys - set(self.compact["tasks"][0]))

    def test_totals_and_document_labels_are_preserved(self):
        for key in ("document_id", "tasks_in_scope", "status_counts", "evidence_rows_total", "llm_called", "notes"):
            self.assertEqual(self.report[key], self.compact[key])
        self.assertEqual(json.dumps(self.compact, ensure_ascii=False).count('"context"'), 0)
        json.dumps(self.compact)

    def test_located_missing_forms_are_carried_for_review(self):
        row = {task["task_id"]: task for task in self.compact["tasks"]}["D1-ET0002"]
        self.assertEqual(["impregnation"], row["located_missing_forms"])

    def test_case_insensitive_fast_path_still_locates(self):
        index = {"Catalyst": [{"form": "PT/AL2O3", "registry_family": "catalyst_type",
                              "registry_id": "catalyst_type", "term_id": "T_PT"}]}
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("Catalyst",)),
                                           elements(), index, chunk_element_ids={"E1"})
        self.assertTrue(found["located"], "substring prefilter must not lose case-insensitive matches")
        self.assertEqual("PT/AL2O3", found["evidence"][0]["matched_form"])
        self.assertTrue(found["evidence"][0]["verified_verbatim"])

    def test_absent_form_is_not_loose_matched(self):
        index = {"Catalyst": [{"form": "Pd/Al2O3", "registry_family": "catalyst_type",
                              "registry_id": "catalyst_type", "term_id": "T_PD"}]}
        found = tel.search_missing_endpoint("subject", task("T", "X", domain=("Catalyst",)),
                                           elements(), index, chunk_element_ids={"E1"})
        self.assertFalse(found["located"])


class S04WorkflowWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pilot_llm_workflow as workflow
        cls.workflow = workflow
        cls.source = inspect.getsource(workflow.run_extraction)

    def chunk(self, with_evidence: bool):
        row = {"document_id": "D1", "profile_id": "composition_preparation", "chunk_id": "001",
               "model": "DeepSeek-Flash", "status": "VALID", "schema_validation_status": "PASS",
               "records": [{"record_id": "D1-R0001", "record_type": "Catalyst", "canonical_label": "Pt/Al2O3",
                            "source_anchors": [{"element_id": "E1", "page": 1, "quote": "Pt/Al2O3"}]}],
               "relations": [], "unresolved": [], "warnings": [],
               "request_metrics": {"measurement_status": "LEGACY_NOT_RECORDED"}}
        if with_evidence:
            row["evidence_localization"] = tel.compact_evidence_report(
                tel.locate_document_evidence(PLAN, IR, chunk_element_ids={"E1", "E3"}, alias_index=ALIAS_INDEX))
        return row

    def test_run_loop_locates_evidence_for_every_chunk(self):
        self.assertIn("locate_document_evidence(", self.source)
        self.assertIn("compact_evidence_report(", self.source)
        self.assertIn("build_endpoint_alias_index(schema, terms)", self.source)
        self.assertIn("chunk_element_ids=allowed_ids", self.source)

    def test_evidence_enters_the_prompt_only_through_the_shared_channel_builder(self):
        """S02.4b recorded that located evidence reached the ledger but never the request.

        U10b closed that gap (PI P5-S02.6 §2), so the surviving guard here is the single-implementation rule:
        no stage may bolt its own `evidence=` parameter onto the prompt builders. Evidence enters only as
        `knowledge_channels`, and `test_p5_s026_u10b_knowledge_channels.py` is what proves those channels carry
        the located rows into the bytes that are sent.
        """
        import schema_prompt_compiler as spc
        for function in (self.workflow.build_messages, self.workflow.measure_request, spc.compile_profile_contract):
            self.assertFalse([name for name in inspect.signature(function).parameters if "evidence" in name],
                             function.__name__)
        self.assertIn("knowledge_channels", inspect.signature(self.workflow.build_messages).parameters)
        self.assertIn('result["evidence_localization"] = evidence', self.source)
        self.assertIn("messages = build_messages(doc, profile, tasks, units, relations,", self.source)

    def test_report_renders_planned_task_evidence_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.html"
            self.workflow.make_report_html("D1", Path(tmp), [self.chunk(True)], "examples/x.pdf", out)
            body = out.read_text(encoding="utf-8")
        self.assertIn("<h2>Planned task evidence localization</h2>", body)
        self.assertIn("D1-ET0001", body)
        self.assertIn(tel.EVIDENCE_STATUS_COMPLETE, body)
        self.assertIn(tel.EVIDENCE_STATUS_SIBLING, body)
        self.assertIn("impregnation", body)
        self.assertIn("none of it is an extracted paper relation", body)

    def test_report_marks_historical_chunks_as_not_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.html"
            self.workflow.make_report_html("D1", Path(tmp), [self.chunk(False)], "examples/x.pdf", out)
            body = out.read_text(encoding="utf-8")
        self.assertIn("NOT_RECORDED", body)
        self.assertNotIn("D1-ET0001", body)


class S04ProfileContractSkipTests(unittest.TestCase):
    """A runtime profile may request record types the frozen Schema v0.4 does not declare."""

    KNOWN_UNDECLARED = {"mechanism_argument_and_evidence": ["Assertion"]}

    @classmethod
    def setUpClass(cls):
        import pilot_llm_workflow as workflow
        from pilot_workflow import load_config
        cls.workflow = workflow
        cls.source = inspect.getsource(workflow.run_extraction)
        cfg = load_config()
        schema, runtime, _, _, _ = workflow.load_prompt_material(cfg)
        declared = set(schema.get("_compiled_record_types") or schema.get("record_types") or {})
        cls.declared = declared
        cls.undeclared = {row["profile_id"]: sorted(set(row.get("candidate_record_types") or []) - declared)
                          for row in runtime.get("extraction_profiles", [])}

    def test_guard_runs_before_the_prompt_contract_compiles(self):
        guard = self.source.index("undeclared_types = sorted(")
        compile_call = self.source.index("profile_contract = compile_profile_contract(")
        self.assertLess(guard, compile_call)
        self.assertIn('if undeclared_types:', self.source)
        self.assertIn("skipped_profiles.append(skipped)", self.source)

    def test_known_material_gap_is_pinned_and_nothing_else_is_undeclared(self):
        reported = {profile: types for profile, types in self.undeclared.items() if types}
        self.assertEqual(self.KNOWN_UNDECLARED, reported,
                         "Profile record-type contract changed; update the gap registry, do not widen the Schema silently.")

    def test_only_the_undeclared_type_is_missing_from_the_declared_set(self):
        self.assertNotIn("Assertion", self.declared)
        for name in ("Claim", "Hypothesis", "Evidence", "Observation"):
            self.assertIn(name, self.declared)

    def test_schema_is_not_widened_in_memory_to_hide_the_gap(self):
        for assignment in ('schema["record_types"] =', 'schema["_compiled_record_types"] =',
                           'record_types"].append', 'candidate_record_types"] ='):
            self.assertNotIn(assignment, self.source, assignment)
        self.assertIn("Schema was not modified", self.source)

    def test_report_renders_the_profile_gap_and_stays_silent_without_one(self):
        skipped = [{"document_id": "D1", "profile_id": "mechanism_argument_and_evidence",
                    "status": "PROFILE_CONTRACT_NOT_IN_SCHEMA", "undeclared_record_types": ["Assertion"],
                    "planned_chunks": 2, "planned_tasks": 3,
                    "chunks": ["mechanism_argument_and_evidence/chunk_001.json",
                               "mechanism_argument_and_evidence/chunk_002.json"]}]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.html"
            chunk = {"document_id": "D1", "profile_id": "composition_preparation", "chunk_id": "001",
                     "model": "DeepSeek-Flash", "status": "VALID", "schema_validation_status": "PASS",
                     "records": [], "relations": [], "unresolved": [], "warnings": [],
                     "request_metrics": {"measurement_status": "LEGACY_NOT_RECORDED"}}
            self.workflow.make_report_html("D1", Path(tmp), [chunk], "examples/x.pdf", out, skipped_profiles=skipped)
            with_gap = out.read_text(encoding="utf-8")
            self.workflow.make_report_html("D1", Path(tmp), [chunk], "examples/x.pdf", out)
            without_gap = out.read_text(encoding="utf-8")
        self.assertIn("Profile not run: mechanism_argument_and_evidence", with_gap)
        self.assertIn("undeclared record type(s): Assertion", with_gap)
        self.assertIn("2 chunk(s) not run", with_gap)
        self.assertIn("3 planned task(s) not sent", with_gap)
        self.assertIn("material gap awaiting expert decision", with_gap)
        self.assertNotIn("Profile not run", without_gap)


class S04ValidatorUnhashableRefTests(unittest.TestCase):
    """A model may return an object where a string reference is required; that is a validation error, not a crash.

    A TypeError here aborts every remaining chunk in the batch, so the failure mode is silent data loss
    rather than a NEEDS_REVIEW row. The clean fixture is the control that makes each mutation meaningful.
    """

    @classmethod
    def setUpClass(cls):
        import pilot_llm_workflow as workflow
        from pilot_workflow import load_config
        cls.validate_payload = staticmethod(workflow.validate_payload)
        cfg = load_config()
        schema, _, _, _, _ = workflow.load_prompt_material(cfg)
        cls.schema = schema
        cls.version = schema.get("schema_metadata", {}).get("version")

    def payload(self):
        anchor = {"document_id": "DOC-TEST", "element_id": "E1", "element_type": "PARAGRAPH"}
        return {
            "document_id": "DOC-TEST", "profile_id": "characterization_measurement",
            "records": [
                {"record_id": "P1", "document_id": "DOC-TEST", "record_type": "CharacterizationProcess",
                 "surface_form": "XRD", "canonical_label": None, "vocabulary_ref": None,
                 "mapping_status": "UNMAPPED_CANDIDATE", "information_status": "REPORTED", "origin": "AUTHOR_STATED",
                 "provenance": {"schema_version": self.version}, "fields": {}, "source_anchors": [dict(anchor)]},
                {"record_id": "F1", "document_id": "DOC-TEST", "record_type": "CharacterizationFeature",
                 "surface_form": "peak at 2theta", "canonical_label": None, "vocabulary_ref": None,
                 "mapping_status": "NOT_APPLICABLE", "information_status": "REPORTED", "origin": "DIRECT_OBSERVATION",
                 "provenance": {"schema_version": self.version}, "fields": {}, "source_anchors": [dict(anchor)]},
            ],
            "relations": [{"relation_id": "R1", "document_id": "DOC-TEST", "subject_ref": "P1",
                           "predicate": "HAS_FEATURE", "object_ref": "F1", "mapping_status": "EXACT",
                           "directionality": "DIRECTED", "qualifiers": {}, "origin": "AUTHOR_STATED",
                           "information_status": "REPORTED", "source_anchors": [dict(anchor)]}],
            "unresolved": [], "warnings": [],
        }

    def validate(self, payload):
        return self.validate_payload(payload, {"E1"}, "DOC-TEST", "characterization_measurement", self.schema)

    def test_clean_fixture_validates_without_errors(self):
        self.assertEqual([], self.validate(self.payload()))

    def test_control_string_reference_is_reported_with_its_value(self):
        payload = self.payload()
        payload["relations"][0]["subject_ref"] = "P9"
        self.assertIn("relation[0]_unresolved_subject:P9", self.validate(payload))

    def test_object_subject_ref_is_flagged_instead_of_raising(self):
        payload = self.payload()
        payload["relations"][0]["subject_ref"] = {"record_id": "P1"}
        self.assertIn("relation[0]_unresolved_subject:<dict>", self.validate(payload))

    def test_list_object_ref_is_flagged_instead_of_raising(self):
        payload = self.payload()
        payload["relations"][0]["object_ref"] = ["F1"]
        self.assertIn("relation[0]_unresolved_object:<list>", self.validate(payload))

    def test_object_predicate_is_flagged_and_skips_the_domain_range_check(self):
        payload = self.payload()
        payload["relations"][0]["predicate"] = {"id": "HAS_FEATURE"}
        errors = self.validate(payload)
        self.assertIn("relation[0]_unknown_predicate:<dict>", errors)
        self.assertFalse([e for e in errors if "type_mismatch" in e], errors)

    def test_object_record_type_is_flagged_and_skips_the_field_declaration_check(self):
        payload = self.payload()
        payload["records"][0]["record_type"] = {"name": "CharacterizationProcess"}
        errors = self.validate(payload)
        self.assertIn("record[0]_unknown_record_type:<dict>", errors)
        self.assertFalse([e for e in errors if "fields_not_in_schema" in e], errors)

    def test_object_anchor_element_id_is_flagged_for_records_and_relations(self):
        payload = self.payload()
        payload["records"][0]["source_anchors"][0]["element_id"] = {"id": "E1"}
        payload["relations"][0]["source_anchors"][0]["element_id"] = ["E1"]
        errors = self.validate(payload)
        self.assertIn("record[0]_unknown_element_id:<dict>", errors)
        self.assertIn("relation[0]_unknown_element_id:<list>", errors)

    def test_object_enum_value_is_flagged_instead_of_raising(self):
        payload = self.payload()
        payload["records"][0]["mapping_status"] = {"value": "EXACT_MATCH"}
        payload["relations"][0]["directionality"] = {"value": "DIRECTED"}
        errors = self.validate(payload)
        self.assertIn("record[0]_invalid_mapping_status", errors)
        self.assertIn("relation[0]_invalid_directionality", errors)

    def test_membership_helper_does_not_swallow_a_real_container_type_error(self):
        import pilot_llm_workflow as workflow
        self.assertTrue(workflow._not_a_member({"a": 1}, {"a": 1}))
        self.assertFalse(workflow._not_a_member("x", {"x"}))
        self.assertTrue(workflow._not_a_member("y", {"x"}))


class S04ReportRobustnessTests(unittest.TestCase):
    """The report stage renders untrusted model payloads; one object-valued ref must not lose the whole document report."""

    @classmethod
    def setUpClass(cls):
        import pilot_llm_workflow as workflow
        cls.make_report_html = staticmethod(workflow.make_report_html)

    def chunk(self):
        anchor = {"document_id": "D1", "element_id": "E1", "element_type": "PARAGRAPH"}
        return {
            "document_id": "D1", "profile_id": "characterization_measurement", "chunk_id": "001",
            "model": "DeepSeek-Flash", "status": "NEEDS_REVIEW", "schema_validation_status": "FAIL",
            "validation_errors": ["relation[0]_unresolved_subject:<dict>"],
            "records": [
                {"record_id": {"record_id": "R1"}, "document_id": "D1", "record_type": {"name": "X"},
                 "surface_form": "obj id sample", "mapping_status": "NOT_APPLICABLE",
                 "information_status": "REPORTED", "origin": "AUTHOR_STATED",
                 "provenance": {"schema_version": "0.4.1-candidate"}, "fields": {}, "source_anchors": [anchor]},
                {"record_id": "R2", "document_id": "D1", "record_type": "CharacterizationProcess",
                 "surface_form": "XRD", "mapping_status": "NOT_APPLICABLE", "information_status": "REPORTED",
                 "origin": "AUTHOR_STATED", "provenance": {"schema_version": "0.4.1-candidate"}, "fields": {},
                 "source_anchors": [anchor]},
            ],
            "relations": [
                {"relation_id": "X1", "document_id": "D1", "subject_ref": {"record_id": "R2"}, "predicate": "HAS_FEATURE",
                 "object_ref": {"record_id": "R3"}, "mapping_status": "EXACT", "directionality": "DIRECTED",
                 "qualifiers": {}, "origin": "AUTHOR_STATED", "information_status": "REPORTED", "source_anchors": [anchor]},
                {"relation_id": "X2", "document_id": "D1", "subject_ref": "R2", "predicate": "HAS_FEATURE",
                 "object_ref": None, "mapping_status": "UNRESOLVED_EXTERNAL_TARGET", "directionality": "DIRECTED",
                 "qualifiers": {}, "origin": "AUTHOR_STATED", "information_status": "REPORTED", "source_anchors": [anchor]},
            ],
            "unresolved": [], "warnings": [],
            "request_metrics": {"measurement_status": "LEGACY_NOT_RECORDED"},
        }

    def render(self, chunks):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "report.html"
            self.make_report_html("D1", Path(tmp), chunks, "examples/x.pdf", out)
            return out.read_text(encoding="utf-8")

    def test_object_valued_payload_references_render_instead_of_crashing(self):
        text = self.render([self.chunk()])
        self.assertIn("invalid reference", text)
        self.assertIn("target outside this document", text)
        self.assertIn("Other structured records", text)
        self.assertIn("obj id sample", text)

    def test_a_legal_external_target_is_not_labelled_invalid(self):
        chunk = self.chunk()
        chunk["relations"] = [chunk["relations"][1]]
        text = self.render([chunk])
        self.assertIn("target outside this document", text)
        self.assertNotIn("invalid reference", text)

    def test_string_endpoints_still_link_normally(self):
        chunk = self.chunk()
        chunk["relations"] = [{"relation_id": "X3", "document_id": "D1", "subject_ref": "R2", "predicate": "HAS_FEATURE",
                               "object_ref": "R2", "mapping_status": "EXACT", "directionality": "DIRECTED",
                               "qualifiers": {}, "origin": "AUTHOR_STATED", "information_status": "REPORTED",
                               "source_anchors": chunk["records"][1]["source_anchors"]}]
        text = self.render([chunk])
        self.assertIn("href='#R2'", text)
        self.assertNotIn("invalid reference", text)
        self.assertNotIn("target outside this document", text)


if __name__ == "__main__":
    unittest.main()
