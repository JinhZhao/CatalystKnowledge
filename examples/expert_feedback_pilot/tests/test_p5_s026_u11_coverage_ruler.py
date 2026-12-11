"""U11: the six-state coverage ruler must be executable, not only a bench script (PI P5-S02.6 §5).

`knowledge_coverage_checker` decides, for every planned task of a chunk, whether the directed question was
answered, declined with a reason, silently dropped, or never sent. Those six states are the number the U12
report quotes, so they are pinned here against synthetic artifacts whose ground truth is known by
construction. Every behaviour test is paired with a mutation control: the same artifact, edited in exactly the
way that should break the claim, has to be reported differently. A ruler that cannot see a planted defect is
not a ruler.

No gateway, no credential, no writes.
"""

from __future__ import annotations

import collections
import copy
import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import knowledge_coverage_checker as kcc  # noqa: E402

DOC, PROFILE, CHUNK = "D1", "characterization_measurement", "001"
TEXTS = {"E1": "The Pt/Al2O3 catalyst was prepared by impregnation and dried at 110 C.",
         "E2": "CO conversion reached 98 percent at 220 C over the fresh catalyst.",
         "E3": "XRD shows a hexagonal MCM-56 framework with no stacked layers.",
         "E9": "Reference 15 reports the same method on a different support."}
IR_TEXTS = dict(TEXTS)


def planned(task_id, *, eligible=True, predicate="COMPOSED_OF"):
    return {"task_id": task_id, "prompt_eligible": eligible, "canonical_predicate": predicate}


def directive(task_id, predicate, snippet_ids, *, evidence_status="EVIDENCE_LOCATED_IN_CHUNK"):
    return {"task_id": task_id, "predicate": predicate, "evidence_status": evidence_status,
            "snippet_refs": [{"snippet_id": sid, "role": "subject"} for sid in snippet_ids],
            "subject_surface_forms": ["Pt/Al2O3"], "object_surface_forms": ["alumina"]}


def snippet(sid, element_id, *, in_chunk=True):
    return {"snippet_id": sid, "element_id": element_id, "in_chunk": in_chunk, "page": 1,
            "locator": f"page:1/{sid}", "quote": TEXTS[element_id]}


def record(record_id, element_id, *, record_type="CharacterizationProcess", quote=None):
    return {"record_id": record_id, "document_id": DOC, "record_type": record_type,
            "surface_form": "XRD", "source_anchors": [{"document_id": DOC, "element_id": element_id,
                                                       "quote": quote or TEXTS[element_id]}]}


def relation(relation_id, subject, object_, predicate, element_id):
    return {"relation_id": relation_id, "document_id": DOC, "subject_ref": subject, "object_ref": object_,
            "predicate": predicate, "source_anchors": [{"document_id": DOC, "element_id": element_id,
                                                        "quote": TEXTS[element_id]}]}


def artifact(*, records, relations, unresolved, chunks, citable=None, directives=(), snippets=(),
            evidence_rows=(), status="VALID"):
    return {"document_id": DOC, "profile_id": PROFILE, "chunk_id": CHUNK, "status": status,
            "source_element_ids": sorted(chunks), "citable_element_ids": sorted(citable or chunks),
            "knowledge_channels": {"channel_version": "test", "task_directives": list(directives),
                                   "evidence_snippets": list(snippets), "channel_stats": {}},
            "evidence_localization": {"tasks": list(evidence_rows)},
            "records": list(records), "relations": list(relations), "unresolved": list(unresolved)}


def classify(art, tasks):
    return kcc.classify_chunk(planned_tasks=tasks, artifact=art, ir_texts=IR_TEXTS)


def states(report):
    return {row["task_id"]: row["state"] for row in report["tasks"]}


class SixStateTests(unittest.TestCase):
    """One task per state in a single artifact, so the partition is exercised rather than described."""

    def setUp(self):
        self.tasks = [planned("T-IN"), planned("T-OFF"), planned("T-UNR"), planned("T-NAP"),
                      planned("T-NS1", eligible=False), planned("T-NS2"), planned("T-NS3")]
        self.directives = [directive("T-IN", "COMPOSED_OF", ["S1"]),
                           directive("T-OFF", "MEASURES", ["S2"]),
                           directive("T-UNR", "HAS_CONDITION", ["S1"]),
                           directive("T-NAP", "SYNERGIZES_WITH", ["S1"])]
        self.snippets = [snippet("S1", "E1"), snippet("S2", "E9", in_chunk=False)]
        self.art = artifact(records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                            relations=[relation("L1", "R1", "R2", "COMPOSED_OF", "E1"),
                                       relation("L2", "R1", "R2", "MEASURES", "E9")],
                            unresolved=[{"task_id": "T-UNR", "reason": "RELATION_ENDPOINT_TYPE_NOT_ALLOWED",
                                         "details": "Predicate HAS_CONDITION is not among the allowed predicates."}],
                            chunks={"E1", "E2"}, snippets=self.snippets, directives=self.directives,
                            evidence_rows=[{"task_id": "T-NS2", "evidence_status": "EVIDENCE_NOT_GROUNDED"}])
        self.report = classify(self.art, self.tasks)

    def test_every_state_is_reached_once_and_the_partition_is_complete(self):
        self.assertEqual(states(self.report),
                         {"T-IN": kcc.COVERED_IN_CHUNK_EVIDENCE,
                          "T-OFF": kcc.COVERED_BY_OFF_CHUNK_EVIDENCE,
                          "T-UNR": kcc.EXPLICIT_UNRESOLVED_WITH_REASON,
                          "T-NAP": kcc.SENT_BUT_NOT_ADDRESSED,
                          "T-NS1": kcc.NOT_SENT_TO_REQUEST,
                          "T-NS2": kcc.NOT_SENT_TO_REQUEST,
                          "T-NS3": kcc.NOT_SENT_TO_REQUEST})
        self.assertEqual(sum(self.report["counts"].values()), len(self.tasks))

    def test_not_sent_tasks_name_which_of_the_three_causes_lost_them(self):
        self.assertEqual(self.report["not_sent_reasons"],
                         {"not_prompt_eligible": 1, "not_relevant_to_chunk": 1, "no_evidence_row": 1})
        by_id = {row["task_id"]: row for row in self.report["tasks"]}
        self.assertEqual(by_id["T-NS1"]["not_sent_reason"], "not_prompt_eligible")
        self.assertEqual(by_id["T-NS2"]["not_sent_reason"], "not_relevant_to_chunk")
        self.assertEqual(by_id["T-NS3"]["not_sent_reason"], "no_evidence_row")

    def test_a_relation_carrying_the_predicate_is_what_earns_coverage(self):
        row = next(r for r in self.report["tasks"] if r["task_id"] == "T-IN")
        self.assertEqual(row["signals"][0]["kind"], "relation")
        self.assertEqual(row["signals"][0]["relation_id"], "L1")

    def test_control_removing_the_predicate_relation_reopens_the_task_as_a_gap(self):
        tampered = copy.deepcopy(self.art)
        tampered["relations"] = [row for row in tampered["relations"] if row["predicate"] != "COMPOSED_OF"]
        report = classify(tampered, self.tasks)
        row = next(r for r in report["tasks"] if r["task_id"] == "T-IN")
        self.assertEqual(row["state"], kcc.SENT_BUT_NOT_ADDRESSED,
                         "the paragraph is still cited by other records, but the directed predicate is gone")
        self.assertEqual([s["kind"] for s in row["signals"]], ["generic_citation_not_credited"])
        entry = next(e for e in kcc.directed_supplement_work([report]) if e["document_id"] == DOC)
        self.assertIn("T-IN", entry["only_task_ids"])
        self.assertEqual(entry["gap_kinds"], {"evidence_used_for_another_predicate": 2})
        self.assertEqual(sorted(entry["only_task_ids"]), ["T-IN", "T-NAP"])
        self.assertEqual(row["legacy_route"], "cited_located_evidence",
                         "the closed U10b route still counts this as handled, and the disagreement is recorded")

    def test_control_unlisted_directive_moves_off_the_supplement_list(self):
        tampered = copy.deepcopy(self.art)
        tampered["knowledge_channels"]["task_directives"] = [
            row for row in tampered["knowledge_channels"]["task_directives"] if row["task_id"] != "T-NAP"]
        tampered["evidence_localization"]["tasks"] = []
        report = classify(tampered, self.tasks)
        row = next(r for r in report["tasks"] if r["task_id"] == "T-NAP")
        self.assertEqual(row["state"], kcc.NOT_SENT_TO_REQUEST)
        self.assertEqual(row["not_sent_reason"], "no_evidence_row")
        self.assertNotIn("T-NAP", [task_id for entry in kcc.directed_supplement_work([report])
                                   for task_id in entry["only_task_ids"]])

    def test_a_task_that_never_reached_the_request_is_not_supplement_work(self):
        work = kcc.directed_supplement_work([classify(self.art, [planned("T-NS1", eligible=False)])])
        self.assertEqual(work, [], "a directive that was never sent cannot be recovered by re-asking it")


class PrecedenceTests(unittest.TestCase):
    """The over-count found while reconciling DOC009/characterization_measurement/chunk_001."""

    def setUp(self):
        self.tasks = [planned("T-DECLINED", predicate="HAS_CONDITION")]
        self.art = artifact(
            records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
            relations=[relation("L1", "R1", "R2", "HAS_FEATURE", "E1")],
            unresolved=[{"task_id": "T-DECLINED", "reason": "RELATION_ENDPOINT_TYPE_NOT_ALLOWED",
                         "details": "Predicate HAS_CONDITION is not among the profile_contract predicates."}],
            chunks={"E1", "E2"},
            snippets=[snippet("S1", "E1")],
            directives=[directive("T-DECLINED", "HAS_CONDITION", ["S1"])])

    def test_generic_citation_of_the_same_paragraph_does_not_answer_a_declined_directive(self):
        report = classify(self.art, self.tasks)
        row = report["tasks"][0]
        self.assertEqual(row["state"], kcc.EXPLICIT_UNRESOLVED_WITH_REASON)
        self.assertIn("generic_citation_not_credited", [s["kind"] for s in row["signals"]])
        self.assertEqual(report["counts"][kcc.COVERED_IN_CHUNK_EVIDENCE], 0)

    def test_control_removing_the_filing_turns_a_decline_into_an_open_gap(self):
        self.assertEqual(classify(self.art, self.tasks)["tasks"][0]["state"], kcc.EXPLICIT_UNRESOLVED_WITH_REASON)
        without_filing = copy.deepcopy(self.art)
        without_filing["unresolved"] = []
        report = classify(without_filing, self.tasks)
        self.assertEqual(report["tasks"][0]["state"], kcc.SENT_BUT_NOT_ADDRESSED,
                         "the filing is the only thing withheld here, so the state must move off UNRESOLVED")
        self.assertEqual([entry["only_task_ids"] for entry in kcc.directed_supplement_work([report])],
                         [["T-DECLINED"]])
        self.assertEqual(kcc.directed_supplement_work([classify(self.art, self.tasks)]), [],
                         "a reasoned decline is not something a re-call can answer differently")

    def test_control_removing_the_citation_leaves_the_filing_visible(self):
        without_citation = copy.deepcopy(self.art)
        without_citation["records"] = [record("R1", "E2")]
        without_citation["relations"] = [relation("L1", "R1", "R2", "HAS_FEATURE", "E2")]
        report = classify(without_citation, self.tasks)
        self.assertEqual(report["tasks"][0]["state"], kcc.EXPLICIT_UNRESOLVED_WITH_REASON)
        self.assertNotIn("generic_citation_not_credited", [s["kind"] for s in report["tasks"][0]["signals"]])

    def test_a_relation_with_the_requested_predicate_outranks_an_unresolved_filing(self):
        art = copy.deepcopy(self.art)
        art["relations"].append(relation("L2", "R1", "R2", "HAS_CONDITION", "E1"))
        report = classify(art, self.tasks)
        self.assertEqual(report["tasks"][0]["state"], kcc.COVERED_IN_CHUNK_EVIDENCE,
                         "the model did structure the requested relation, so the extra filing is not a gap")
        self.assertEqual(report["tasks"][0]["signals"][0]["relation_id"], "L2")


class EmptyOutputTests(unittest.TestCase):
    def test_a_valid_but_empty_chunk_is_its_own_state_not_a_pass(self):
        art = artifact(records=[], relations=[], unresolved=[], chunks={"E1"},
                       snippets=[snippet("S1", "E1")], directives=[directive("T-IN", "COMPOSED_OF", ["S1"])])
        report = classify(art, [planned("T-IN")])
        self.assertTrue(report["output_empty"])
        self.assertEqual(report["counts"][kcc.SENT_BUT_CHUNK_OUTPUT_EMPTY], 1)
        self.assertEqual(kcc.directed_supplement_work([report])[0]["only_task_ids"], ["T-IN"])

    def test_control_a_single_record_moves_the_task_out_of_the_empty_state(self):
        art = artifact(records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                       relations=[relation("L1", "R1", "R2", "COMPOSED_OF", "E1")],
                       unresolved=[], chunks={"E1"},
                       snippets=[snippet("S1", "E1")], directives=[directive("T-IN", "COMPOSED_OF", ["S1"])])
        report = classify(art, [planned("T-IN")])
        self.assertFalse(report["output_empty"])
        self.assertEqual(report["counts"][kcc.SENT_BUT_CHUNK_OUTPUT_EMPTY], 0)


class UnitCoverageTests(unittest.TestCase):
    def test_units_that_reached_no_record_are_counted_from_the_artifact(self):
        art = artifact(records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                       relations=[relation("L1", "R1", "R2", "HAS_FEATURE", "E1")],
                       unresolved=[], chunks={"E1", "E2", "E3"},
                       snippets=[snippet("S1", "E1")], directives=[])
        coverage = classify(art, [planned("T-IN")])["unit_coverage"]
        self.assertEqual(coverage["source_units"], 3)
        self.assertEqual(coverage["cited_units"], 1)
        self.assertEqual(coverage["uncited_units"], ["E2", "E3"])
        self.assertEqual(coverage["cited_ratio"], round(1 / 3, 4))

    def test_control_a_citation_outside_the_chunk_is_not_a_cited_source_unit(self):
        art = artifact(records=[record("R1", "E9"), record("R2", "E9", record_type="CharacterizationFeature")],
                       relations=[relation("L1", "R1", "R2", "HAS_FEATURE", "E9")],
                       unresolved=[], chunks={"E1", "E2"}, citable={"E1", "E2", "E9"},
                       snippets=[snippet("S1", "E9", in_chunk=False)], directives=[])
        coverage = classify(art, [planned("T-IN")])["unit_coverage"]
        self.assertEqual((coverage["source_units"], coverage["cited_units"]), (2, 0))
        self.assertEqual(coverage["uncited_units"], ["E1", "E2"])


class RedLineTests(unittest.TestCase):
    def base(self):
        return artifact(records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                        relations=[relation("L1", "R1", "R2", "HAS_FEATURE", "E1")],
                        unresolved=[{"task_id": "T-UNR", "reason": "RELATION_ENDPOINT_NOT_REPORTED",
                                     "details": "The object is not reported in these units."}],
                        chunks={"E1", "E2"}, snippets=[snippet("S1", "E1")],
                        directives=[directive("T-UNR", "HAS_CONDITION", ["S1"])])

    def test_a_clean_chunk_raises_no_evidence_free_findings(self):
        report = classify(self.base(), [planned("T-UNR", predicate="HAS_CONDITION")])
        self.assertEqual(report["evidence_free_findings"], [])
        self.assertEqual(kcc.rollup([report])["red_lines"]["evidence_free_findings"], 0)

    def test_every_planted_unsupported_fact_is_caught(self):
        cases = {
            "record without any anchor": ("records", lambda art: art["records"].__setitem__(
                0, {k: v for k, v in art["records"][0].items() if k != "source_anchors"}), "NO_ANCHOR"),
            "anchor outside the citable set": ("citable", lambda art: art.__setitem__(
                "citable_element_ids", ["E2"]), "ANCHOR_OUTSIDE_CITABLE"),
            "anchor that is not in the IR": ("ir", lambda art: art["records"][0]["source_anchors"][0].__setitem__(
                "element_id", "E77"), "ANCHOR_NOT_IN_IR"),
            "quote that is not verbatim": ("quote", lambda art: art["records"][0]["source_anchors"][0].__setitem__(
                "quote", "The catalyst was prepared by spin-coating."), "QUOTE_NOT_VERBATIM"),
            "relation with a dangling endpoint": ("relations", lambda art: art["relations"][0].__setitem__(
                "object_ref", "R404"), "ENDPOINT_WITHOUT_RECORD"),
        }
        for label, (kind, mutate, finding) in cases.items():
            with self.subTest(label):
                art = self.base()
                if kind != "ir":
                    mutate(art)
                    report = classify(art, [planned("T-UNR", predicate="HAS_CONDITION")])
                else:
                    report = kcc.classify_chunk(planned_tasks=[planned("T-UNR", predicate="HAS_CONDITION")],
                                                artifact=mutate(art) or art, ir_texts={"E1": TEXTS["E1"]})
                kinds = {row["kind"] for row in report["evidence_free_findings"]}
                self.assertIn(finding, kinds)

    def test_rollup_separates_dangling_endpoints_from_evidence_free_facts(self):
        art = self.base()
        art["relations"][0]["object_ref"] = "R404"
        roll = kcc.rollup([classify(art, [planned("T-UNR", predicate="HAS_CONDITION")])])
        self.assertEqual(roll["red_lines"]["dangling_relation_endpoints"], 1)
        self.assertEqual(roll["red_lines"]["evidence_free_findings"], 0,
                         "a demoted endpoint is a shape defect, not an invented scientific fact")

    def test_unresolved_needs_both_a_reason_and_checkable_text_under_any_alias_key(self):
        for key in kcc.EXPLANATION_KEYS:
            art = self.base()
            art["unresolved"][0] = {"task_id": "T-UNR", "reason": "RELATION_ENDPOINT_NOT_REPORTED", key: "text"}
            report = classify(art, [planned("T-UNR", predicate="HAS_CONDITION")])
            self.assertEqual(report["diagnostics"]["unresolved_without_explanation"], 0, key)
            self.assertEqual(report["unresolved_shape"]["explanation_keys"], {key: 1})

    def test_control_an_unresolved_item_with_only_a_reason_is_a_red_line(self):
        art = self.base()
        art["unresolved"][0] = {"task_id": "T-UNR", "reason": "RELATION_ENDPOINT_NOT_REPORTED"}
        report = classify(art, [planned("T-UNR", predicate="HAS_CONDITION")])
        self.assertEqual(report["diagnostics"]["unresolved_without_explanation"], 1)
        roll = kcc.rollup([report])
        self.assertEqual(roll["red_lines"]["unresolved_without_explanation"], 1)
        self.assertEqual(roll["red_lines"]["unresolved_without_reason"], 0,
                         "the reason code is present; only the checkable text is missing")

    def test_a_terminal_state_outside_valid_failed_is_counted(self):
        art = self.base()
        art["status"] = "NEEDS_REVIEW"
        roll = kcc.rollup([classify(art, [planned("T-UNR", predicate="HAS_CONDITION")])])
        self.assertEqual(roll["red_lines"]["terminal_states_outside_valid_failed"], 1)


class ExplanationOwnershipTests(unittest.TestCase):
    """The frozen U10b run has two explanation-less items, all engine-written demotions: disclose, do not hide."""

    def build(self, reasons):
        art = artifact(records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                       relations=[relation("L1", "R1", "R2", "HAS_FEATURE", "E1")],
                       unresolved=[{"task_id": f"T-{i}", "reason": reason} for i, reason in enumerate(reasons)],
                       chunks={"E1", "E2"}, snippets=[snippet("S1", "E1")], directives=[])
        return kcc.rollup([classify(art, [planned(f"T-{i}") for i in range(len(reasons))])])

    def test_ownership_split_recomputes_the_red_line_and_names_the_writer(self):
        roll = self.build(["ENDPOINT_TYPE_MISMATCH_DEMOTED", "RELATION_ENDPOINT_NOT_REPORTED"])
        own = roll["unresolved_explanation_ownership"]
        self.assertEqual(own["engine_written"], 1)
        self.assertEqual(own["model_written"], 1)
        self.assertEqual(roll["red_lines"]["unresolved_without_explanation"],
                         own["engine_written"] + own["model_written"])
        self.assertEqual(own["by_reason"], {"ENDPOINT_TYPE_MISMATCH_DEMOTED": 1,
                                            "RELATION_ENDPOINT_NOT_REPORTED": 1})

    def test_control_an_all_engine_run_still_reports_the_same_total(self):
        roll = self.build(["ENDPOINT_TYPE_MISMATCH_DEMOTED"] * 3)
        self.assertEqual(roll["unresolved_explanation_ownership"]["model_written"], 0)
        self.assertEqual(roll["red_lines"]["unresolved_without_explanation"], 3)


class ArtifactShapeTests(unittest.TestCase):
    def test_recovery_artifacts_are_read_through_their_payload(self):
        inner = {"records": [record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                 "relations": [relation("L1", "R1", "R2", "COMPOSED_OF", "E1")], "unresolved": []}
        art = {"document_id": DOC, "profile_id": PROFILE, "chunk_id": CHUNK, "status": "VALID",
               "source_element_ids": ["E1"], "citable_element_ids": ["E1"], "records": 2, "relations": 1,
               "unresolved": 0, "payload": inner,
               "knowledge_channels": {"task_directives": [directive("T-IN", "COMPOSED_OF", ["S1"])],
                                      "evidence_snippets": [snippet("S1", "E1")], "channel_stats": {}},
               "evidence_localization": {"tasks": []}}
        report = classify(art, [planned("T-IN")])
        self.assertEqual(report["counts"][kcc.COVERED_IN_CHUNK_EVIDENCE], 1)
        self.assertFalse(report["output_empty"])

    def test_control_a_count_only_row_without_payload_is_rejected_not_guessed(self):
        art = {"document_id": DOC, "profile_id": PROFILE, "chunk_id": CHUNK, "status": "VALID",
               "source_element_ids": ["E1"], "citable_element_ids": ["E1"], "records": 2, "relations": 1,
               "unresolved": 0,
               "knowledge_channels": {"task_directives": [directive("T-IN", "COMPOSED_OF", ["S1"])],
                                      "evidence_snippets": [snippet("S1", "E1")], "channel_stats": {}}}
        with self.assertRaises(ValueError) as caught:
            classify(art, [planned("T-IN")])
        self.assertIn("no payload", str(caught.exception))


class RollupTests(unittest.TestCase):
    def reports(self):
        good = classify(artifact(
            records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
            relations=[relation("L1", "R1", "R2", "COMPOSED_OF", "E1")], unresolved=[],
            chunks={"E1"}, snippets=[snippet("S1", "E1")], directives=[directive("T-SAME", "COMPOSED_OF", ["S1"])]),
            [planned("T-SAME")])
        bad = classify(artifact(
            records=[record("R1", "E1")], relations=[], unresolved=[],
            chunks={"E1", "E2", "E3"}, snippets=[snippet("S1", "E1")],
            directives=[directive("T-SAME", "COMPOSED_OF", ["S1"])]), [planned("T-SAME")])
        return good, bad

    def test_a_task_covered_in_any_chunk_counts_once_at_its_best_state(self):
        good, bad = self.reports()
        bad["tasks"][0]["state"] = kcc.SENT_BUT_NOT_ADDRESSED
        bad["counts"] = collections.Counter({kcc.SENT_BUT_NOT_ADDRESSED: 1})
        roll = kcc.rollup([bad, good])
        self.assertEqual(roll["document_level_unique_tasks"][kcc.COVERED_IN_CHUNK_EVIDENCE], 1)
        self.assertEqual(roll["document_level_unique_tasks"]["total"], 1)
        self.assertEqual(roll["unique_task_coverage"], 1.0)

    def test_rollup_source_unit_totals_add_up_across_chunks(self):
        good, bad = self.reports()
        roll = kcc.rollup([good, bad])
        self.assertEqual(roll["source_unit_coverage"]["source_units"], 4)
        self.assertEqual(roll["source_unit_coverage"]["cited_units"], 2)
        self.assertEqual(roll["source_unit_coverage"]["uncited_units"], 2)
        self.assertAlmostEqual(roll["source_unit_coverage"]["cited_ratio"], 0.5)

    def test_filed_reasons_are_tallied_so_a_contract_blocker_is_visible(self):
        art = artifact(records=[record("R1", "E1")], relations=[],
                       unresolved=[{"task_id": "T-A", "reason": "RELATION_ENDPOINT_TYPE_NOT_ALLOWED",
                                    "details": "not allowed"},
                                   {"task_id": "T-B", "reason": "RELATION_ENDPOINT_TYPE_NOT_ALLOWED",
                                    "details": "not allowed"}],
                       chunks={"E1"}, snippets=[snippet("S1", "E1")],
                       directives=[directive("T-A", "HAS_CONDITION", ["S1"]), directive("T-B", "MEASURES", ["S1"])])
        report = classify(art, [planned("T-A", predicate="HAS_CONDITION"), planned("T-B", predicate="MEASURES")])
        self.assertEqual(report["filed_reasons"], {"RELATION_ENDPOINT_TYPE_NOT_ALLOWED": 2})
        self.assertEqual(kcc.rollup([report])["filed_reason_totals"], {"RELATION_ENDPOINT_TYPE_NOT_ALLOWED": 2})
        self.assertEqual(kcc.directed_supplement_work([report]), [],
                         "re-asking cannot make a forbidden predicate legal; that gap belongs to the contract")

    def test_legacy_and_strict_rulers_disagree_loudly_rather_than_silently(self):
        report = classify(artifact(
            records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
            relations=[relation("L1", "R1", "R2", "HAS_FEATURE", "E1")],
            unresolved=[{"task_id": "T-DECLINED", "reason": "RELATION_ENDPOINT_TYPE_NOT_ALLOWED",
                         "details": "not allowed"}],
            chunks={"E1"}, snippets=[snippet("S1", "E1")],
            directives=[directive("T-DECLINED", "HAS_CONDITION", ["S1"])]), [planned("T-DECLINED")])
        row = report["tasks"][0]
        self.assertEqual(row["legacy_route"], "cited_located_evidence")
        self.assertEqual(row["state"], kcc.EXPLICIT_UNRESOLVED_WITH_REASON)
        self.assertEqual(report["legacy_counts"], {"cited_located_evidence": 1})
        self.assertEqual(report["counts"][kcc.COVERED_IN_CHUNK_EVIDENCE], 0)


class DeterminismTests(unittest.TestCase):
    def test_the_same_artifact_classifies_identically_twice(self):
        art = artifact(records=[record("R1", "E1"), record("R2", "E1", record_type="CharacterizationFeature")],
                       relations=[relation("L1", "R1", "R2", "COMPOSED_OF", "E1")],
                       unresolved=[{"task_id": "T-X", "reason": "RELATION_ENDPOINT_NOT_REPORTED", "details": "x"}],
                       chunks={"E1", "E2"}, snippets=[snippet("S1", "E1")],
                       directives=[directive("T-X", "HAS_CONDITION", ["S1"])])
        tasks = [planned("T-X"), planned("T-NS", eligible=False)]
        first, second = classify(art, tasks), classify(art, tasks)
        self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                         json.dumps(second, sort_keys=True, ensure_ascii=False))

    def test_classification_does_not_mutate_the_input_artifact(self):
        art = artifact(records=[record("R1", "E1")], relations=[], unresolved=[], chunks={"E1"},
                       snippets=[snippet("S1", "E1")], directives=[directive("T-1", "COMPOSED_OF", ["S1"])])
        before = json.dumps(art, sort_keys=True, ensure_ascii=False)
        classify(art, [planned("T-1")])
        self.assertEqual(before, json.dumps(art, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
