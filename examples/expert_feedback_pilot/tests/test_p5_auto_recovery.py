"""Offline deterministic tests for P5-AUTO-RECOVERY-001.

No LLM call, no credential: a scripted fake service stands in for the gateway, while the real frozen
Schema v0.4.1 and the real unchanged `validate_payload` do the judging. Every recovery class the task
lists gets its own test, plus mutation controls proving each mechanism is load-bearing, plus caps that
prove the engine cannot retry forever.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import auto_recovery_engine as are  # noqa: E402
import pilot_llm_workflow as workflow  # noqa: E402

CFG = workflow.config()
SCHEMA, RUNTIME, TERMS, BY_REF, CROSSWALK = workflow.load_prompt_material(CFG)
SCHEMA_VERSION = SCHEMA["schema_metadata"]["version"]
PROFILE = "characterization_measurement"
DOC = {"document_id": "DOCX", "parent_document_id": None, "path": "docs/DOCX.pdf"}
ELEMENTS = {"DOCX_p1_e0001": "The Pt/Al2O3 catalyst was characterized by XRD on a Bruker D8.",
            "DOCX_p1_e0002": "BET surface area was 96 m2/g measured by N2 physisorption."}
UNITS = [{"element_id": eid, "page": 1, "locator": f"page:1/{eid}", "text": text} for eid, text in ELEMENTS.items()]
ALLOWED = set(ELEMENTS)
ANCHOR_INDEX = {eid: {"element_id": eid, "document_id": "DOCX", "text": text,
                      "source_anchor": {"document_id": "DOCX", "element_id": eid, "element_type": "PARAGRAPH",
                                         "page": 1, "locator": f"page:1/{eid}"}}
                for eid, text in ELEMENTS.items()}
# The gateway severs the socket with an openai.APIConnectionError, and the engine recognises a
# transport failure by the exception class name, so the fixtures must raise a class with that name.
API_CONNECTION_ERROR = type("APIConnectionError", (RuntimeError,), {})


def anchor(eid, **overrides):
    row = {"document_id": "DOCX", "element_id": eid, "element_type": "PARAGRAPH", "page": 1,
           "locator": f"page:1/{eid}", "source_quote": None}
    row.update(overrides)
    return row


def record(rid, rtype="CharacterizationProcess", **overrides):
    row = {"record_id": rid, "document_id": "DOCX", "record_type": rtype, "surface_form": "XRD",
           "canonical_label": "XRD", "vocabulary_ref": None, "mapping_status": "EXACT_MATCH",
           "information_status": "REPORTED", "origin": "AUTHOR_STATED", "fields": {"instrument": "Bruker D8"},
           "provenance": {"schema_version": SCHEMA_VERSION}, "source_anchors": [anchor("DOCX_p1_e0001")]}
    row.update(overrides)
    return row


def relation(predicate="HAS_FEATURE", subject="R1", object_ref="R2", **overrides):
    row = {"relation_id": "L1", "document_id": "DOCX", "subject_ref": subject, "predicate": predicate,
           "object_ref": object_ref, "mapping_status": "EXACT", "directionality": "DIRECTED",
           "qualifiers": {}, "origin": "AUTHOR_STATED", "information_status": "REPORTED",
           "source_anchors": [anchor("DOCX_p1_e0001")]}
    row.update(overrides)
    return row


def payload(**overrides):
    row = {"document_id": "DOCX", "profile_id": PROFILE, "records": [record("R1")], "relations": [],
           "unresolved": [], "warnings": []}
    row.update(overrides)
    return row


class Response:
    def __init__(self, content, finish_reason="stop", usage=None):
        self.content, self.finish_reason = content, finish_reason
        self.usage = usage or {"prompt_tokens": 10, "completion_tokens": 5}


class Raw:
    """A script item that must reach the engine byte-for-byte (a body that is not valid JSON)."""

    def __init__(self, text):
        self.text = text


class FakeService:
    """Scripted stand-in for the gateway; records the messages of every call for prompt assertions.

    A script item may be an exception (raised) or a callable (given the call index and the messages, so
    a child sub-task can answer with an anchor from the units it was actually sent).
    """

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def chat(self, messages, response_format=None):
        self.calls.append(list(messages))
        index = min(len(self.calls) - 1, len(self.script) - 1)
        item = self.script[index]
        if isinstance(item, Raw):
            return Response(item.text)
        if callable(item):
            item = item(len(self.calls), messages)
        if isinstance(item, BaseException):
            raise item
        return Response(json.dumps(item, ensure_ascii=False))


def client_for(script, ledger=None):
    service = FakeService(script)
    ledger = ledger if ledger is not None else {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                                "truncations": 0, "transient_failures": 0, "parse_failures": 0}
    return are.RecoveryClient(service, ledger), service, ledger


def budget(max_rounds=3, max_calls=8, max_failures=2, max_depth=2, stop_after=None):
    return {"max_rounds": max_rounds, "max_calls_per_chunk": max_calls,
            "max_consecutive_transport_failures": max_failures, "max_depth": max_depth,
            "anchor_index": ANCHOR_INDEX, "started_at": 0.0, "stop_after_seconds": stop_after}


def params(max_rounds=3, max_calls=8, max_failures=2, max_depth=1, subtask_chars=200, min_subtask_chars=0):
    return {"max_rounds": max_rounds, "max_calls_per_chunk": max_calls,
            "max_consecutive_transport_failures": max_failures, "max_depth": max_depth,
            "subtask_max_context_chars": subtask_chars, "min_subtask_context_chars": min_subtask_chars,
            "request_context_chars": 9000, "stop_after_seconds": None}


CFG_LLM = {"llm": {"max_context_chars_per_call": 14000}}


class RecoveryCleanPassTests(unittest.TestCase):
    def test_fixture_payload_passes_the_unchanged_validator(self):
        # Positive control for every test below: the clean fixture really is clean.
        self.assertEqual(workflow.validate_payload(payload(), ALLOWED, "DOCX", PROFILE, SCHEMA), [])

    def test_first_pass_valid_returns_valid_with_no_repairs(self):
        client, service, _ = client_for([payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(len(service.calls), 1)
        self.assertEqual(result["rounds"][0]["deterministic_repairs"], [])
        self.assertEqual(result["rounds"][0]["error_classes"], {})

    def test_envelope_identity_is_repaired_without_a_second_call(self):
        broken = payload(document_id="WRONG", profile_id="WRONG")
        broken["records"][0]["document_id"] = "WRONG"
        broken["records"][0]["provenance"] = {}
        client, service, _ = client_for([broken, payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(len(service.calls), 1, "identity fields are known to the runner, so no extra call is spent")
        repairs = result["rounds"][0]["deterministic_repairs"]
        self.assertIn("envelope.document_id", repairs)
        self.assertIn("record[0].provenance.schema_version", repairs)

    def test_envelope_repair_never_touches_scientific_fields(self):
        broken = payload()
        broken["records"][0]["surface_form"] = "XRD pattern"
        broken["records"][0]["fields"]["instrument"] = "Bruker D8"
        snapshot = json.dumps(broken["records"][0]["fields"], ensure_ascii=False)
        are.repair_envelope(broken, "DOCX", PROFILE, SCHEMA_VERSION)
        self.assertEqual(json.dumps(broken["records"][0]["fields"], ensure_ascii=False), snapshot)
        self.assertEqual(broken["records"][0]["surface_form"], "XRD pattern")


class AnchorRestoreTests(unittest.TestCase):
    def test_anchor_element_type_and_page_come_from_the_ir(self):
        broken = payload()
        broken["records"][0]["source_anchors"] = [{"document_id": "DOCX", "element_id": "DOCX_p1_e0001",
                                                   "element_type": "SPECTRUM"}]
        client, service, _ = client_for([broken, payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertIn("record[0].source_anchors[0].element_type_from_ir", result["rounds"][0]["deterministic_repairs"])
        self.assertIn("record[0].source_anchors[0].page_from_ir", result["rounds"][0]["deterministic_repairs"])
        self.assertEqual(len(service.calls), 1)

    def test_unknown_element_id_is_resolved_only_by_a_unique_verbatim_quote(self):
        quoted = ELEMENTS["DOCX_p1_e0002"][:40]
        broken = payload()
        broken["records"][0]["source_anchors"] = [{"document_id": "DOCX", "element_id": "DOCX_p9_e9999",
                                                   "element_type": "PARAGRAPH", "source_quote": quoted}]
        client, service, _ = client_for([broken, payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertIn("record[0].source_anchors[0].element_id_resolved_by_verbatim_quote",
                      result["rounds"][0]["deterministic_repairs"])
        self.assertEqual(result["payload"]["records"][0]["source_anchors"][0]["element_id"], "DOCX_p1_e0002")
        self.assertEqual(len(service.calls), 1)

    def test_ambiguous_quote_is_not_used_to_rewrite_an_element_id(self):
        shared = "The catalyst was reduced at 300 C in hydrogen before testing."
        index = {eid: {"element_id": eid, "document_id": "DOCX", "text": shared,
                       "source_anchor": {"document_id": "DOCX", "element_id": eid, "element_type": "PARAGRAPH",
                                         "page": 1}} for eid in ("DOCX_p1_e0001", "DOCX_p1_e0002")}
        broken = payload()
        broken["records"][0]["source_anchors"] = [{"document_id": "DOCX", "element_id": "DOCX_p9_e9999",
                                                   "element_type": "PARAGRAPH", "source_quote": shared}]
        repairs = are.restore_anchors(json.loads(json.dumps(broken)), index, ALLOWED)
        self.assertNotIn("record[0].source_anchors[0].element_id_resolved_by_verbatim_quote", repairs)
        self.assertIn("record[0].source_anchors[0].element_id_unresolvable_left_for_reask", repairs)
        self.assertEqual(broken["records"][0]["source_anchors"][0]["element_id"], "DOCX_p9_e9999")

    def test_unanchorable_element_id_is_left_for_reask_not_invented(self):
        broken = payload()
        broken["records"][0]["source_anchors"] = [{"document_id": "DOCX", "element_id": "DOCX_p9_e9999",
                                                   "element_type": "PARAGRAPH"}]
        client, service, _ = client_for([broken, payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(len(service.calls), 2, "an unresolvable citation must cost a re-ask, not a fabrication")
        self.assertIn("record[0].source_anchors[0].element_id_unresolvable_left_for_reask",
                      result["rounds"][0]["deterministic_repairs"])

    def test_mutating_the_ir_lookup_cannot_repair_anything(self):
        # Mutation control: with no IR index available the anchor error must survive the repair step.
        broken = payload()
        broken["records"][0]["source_anchors"] = [{"document_id": "DOCX", "element_id": "DOCX_p1_e0001"}]
        self.assertEqual(are.restore_anchors(json.loads(json.dumps(broken)), {}, ALLOWED), [])
        client, service, _ = client_for([broken, payload()])
        empty_budget = budget()
        empty_budget["anchor_index"] = {}
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, empty_budget, 0)
        self.assertEqual(len(service.calls), 2, "without the IR the fix has to come back from the model")


class TargetedReaskTests(unittest.TestCase):
    def test_enum_error_triggers_one_reask_with_schema_allowed_values(self):
        broken = payload()
        broken["records"][0]["origin"] = "GUESSED_ORIGIN"
        client, service, _ = client_for([broken, payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(len(service.calls), 2)
        repair_message = service.calls[1][-1].content
        self.assertIn("REPAIR ROUND", repair_message)
        self.assertIn("invalid_origin", repair_message)
        self.assertEqual(result["rounds"][0]["validator_errors"], ["record[0]_invalid_origin"])
        for allowed in SCHEMA["enums"]["Origin"]:
            self.assertIn(allowed, repair_message, "the re-ask must show the unchanged allowed values")
        self.assertIn("The Schema is not relaxed", repair_message)

    def test_reask_does_not_rewrite_the_answer_itself(self):
        # Mutation control: the engine reports the bad enum but never substitutes a legal value.
        broken = payload()
        broken["records"][0]["origin"] = "GUESSED_ORIGIN"
        snapshot = json.dumps(broken, ensure_ascii=False, sort_keys=True)
        are.repair_envelope(broken, "DOCX", PROFILE, SCHEMA_VERSION)
        are.restore_anchors(broken, ANCHOR_INDEX, ALLOWED)
        self.assertEqual(json.dumps(broken, ensure_ascii=False, sort_keys=True), snapshot)

    def test_offending_subset_excludes_clean_records(self):
        two = payload(records=[record("R1"), record("R2", record_id="R2", surface_form="BET")])
        two["records"][0]["origin"] = "BAD"
        errors = workflow.validate_payload(two, ALLOWED, "DOCX", PROFILE, SCHEMA)
        self.assertEqual(errors, ["record[0]_invalid_origin"])
        subset = are.offending_subset(two, errors, SCHEMA, "DOCX", PROFILE, ALLOWED)
        self.assertEqual([row["record_id"] for row in subset["records"]], ["R1"])
        self.assertEqual(subset["allowed_record_ids"], ["R1", "R2"])
        self.assertNotIn("R2", json.dumps(subset["records"], ensure_ascii=False))

    def test_reask_context_carries_document_instance_predicates_only_where_schema_says_so(self):
        subset = are.offending_subset(payload(), ["relation[0]_registry_only_predicate_not_document_fact:HAS_METRIC"],
                                      SCHEMA, "DOCX", PROFILE, ALLOWED)
        document_predicates = subset["document_instance_predicates"]
        self.assertIn("HAS_FEATURE", document_predicates)
        self.assertIn("USES_TECHNIQUE", document_predicates)
        self.assertNotIn("HAS_METRIC", document_predicates, "registry_only predicates must not be offered as document facts")
        self.assertNotIn("SUBCLASS_OF", document_predicates)
        self.assertEqual(subset["predicate_domain_range"]["HAS_FEATURE"],
                         {"domain": "CharacterizationProcess", "range": "CharacterizationFeature"})

    def test_endpoint_constraint_lines_restate_the_frozen_schema_next_to_the_error(self):
        # Live evidence (trial 3): a sub-task spent two rounds on the same range mismatch because the allowed
        # type was only reachable inside the correction-context blob, so the rule is now printed beside it.
        bad = payload(records=[record("R1"), record("R2", record_id="R2", rtype="Measurement", fields={})],
                      relations=[relation()])
        errors = workflow.validate_payload(bad, ALLOWED, "DOCX", PROFILE, SCHEMA)
        self.assertIn("relation[0]_range_type_mismatch:Measurement:HAS_FEATURE", errors)
        subset = are.offending_subset(bad, errors, SCHEMA, "DOCX", PROFILE, ALLOWED)
        lines = are.endpoint_constraint_lines(errors, subset)
        self.assertEqual(len(lines), 1, "one line per distinct (kind, predicate), not one per duplicate error")
        self.assertIn("HAS_FEATURE: range must be one of CharacterizationFeature", lines[0])
        self.assertIn("you used Measurement", lines[0])
        self.assertIn("domain must be one of CharacterizationProcess", lines[0])

    def test_repair_message_offers_the_unresolved_exit_instead_of_a_dropped_relation(self):
        bad = payload(records=[record("R1"), record("R2", record_id="R2", rtype="Measurement", fields={})],
                      relations=[relation()])
        client, service, _ = client_for([bad, payload()])
        are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        repair_message = service.calls[1][-1].content
        self.assertIn("ENDPOINT TYPE RULES FROM THE FROZEN SCHEMA", repair_message)
        self.assertIn("CharacterizationFeature", repair_message)
        self.assertIn("unresolved", repair_message, "a claim that cannot be typed must be recorded, not deleted")
        self.assertIn("Do not silently drop", repair_message)
        self.assertIn("The Schema is not relaxed", repair_message)

    def test_repair_answer_that_returns_only_offending_objects_cannot_shrink_the_payload(self):
        # Live trial 5 reported VALID on 5 records after round 2 held 16, because the partial repair answer
        # replaced the whole payload. Folding it back is what makes that VALID impossible to manufacture.
        broken = payload(records=[record("R1"), record("R2", record_id="R2"), record("R3", record_id="R3")])
        broken["records"][0]["origin"] = "GUESSED_ORIGIN"
        fixed_only_offender = payload(records=[record("R1")])
        client, service, _ = client_for([broken, fixed_only_offender])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION, budget(), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(len(service.calls), 2)
        self.assertEqual([row["record_id"] for row in result["payload"]["records"]], ["R1", "R2", "R3"],
                         "the records the model had already got right survive the repair round")
        self.assertEqual(result["payload"]["records"][0]["origin"], "AUTHOR_STATED", "the offender is replaced")
        last_round = result["rounds"][-1]
        self.assertEqual(last_round["carried_over_from_previous_round"], (3, 0))
        self.assertEqual(last_round["repair_objects_returned"], 1)
        self.assertEqual(last_round["records"], 3)

    def test_object_the_reask_did_not_fix_keeps_the_chunk_failed_instead_of_vanishing(self):
        broken = payload(records=[record("R1"), record("R2", record_id="R2")])
        broken["records"][0]["origin"] = "GUESSED_ORIGIN"
        broken["records"][1]["record_type"] = "NotARecordType"
        half_fixed = payload(records=[record("R1")])
        client, service, _ = client_for([broken, half_fixed, half_fixed])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=3, max_calls=6), 0)
        self.assertEqual(result["outcome"], "FAILED")
        self.assertEqual(len(result["payload"]["records"]), 2, "the unfixed record is still there and still rejected")
        self.assertIn("record[1]_unknown_record_type", json.dumps(result["errors"], ensure_ascii=False))


class TransportRecoveryTests(unittest.TestCase):
    def test_repeated_connection_failure_splits_the_group_instead_of_rehammering(self):
        script = [API_CONNECTION_ERROR("connection closed"), API_CONNECTION_ERROR("connection closed"),
                  payload(), payload()]
        client, service, ledger = client_for(script)
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=4, max_calls=10, max_failures=2, max_depth=2), 0)
        self.assertEqual(result["outcome"], "SPLIT_REQUIRED")
        self.assertEqual(ledger["transient_failures"], 2)
        self.assertEqual(len(service.calls), 2, "the cap on consecutive transport failures must stop retrying early")

    def test_one_transport_failure_reasks_without_splitting_when_the_cap_is_higher(self):
        script = [API_CONNECTION_ERROR("connection closed"), payload()]
        client, service, ledger = client_for(script)
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=3, max_calls=6, max_failures=2, max_depth=2), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(len(service.calls), 2)
        self.assertEqual(ledger["transient_failures"], 1)

    def test_split_children_merge_into_one_valid_chunk_payload(self):
        import re as _re

        def child_answer(call_index, messages):
            element_id = _re.search(r"DOCX_p1_e\d{4}", messages[-1].content).group(0)
            return payload(records=[record("R1", source_anchors=[anchor(element_id)])])

        units = [{"element_id": f"DOCX_p1_e{i:04d}", "page": 1, "text": f"unit {i} text about catalyst {i}"}
                 for i in range(6)]
        index = {unit["element_id"]: {"element_id": unit["element_id"], "document_id": "DOCX", "text": unit["text"],
                                      "source_anchor": {"document_id": "DOCX", "element_id": unit["element_id"],
                                                        "element_type": "PARAGRAPH", "page": 1}} for unit in units}
        run_params = params(max_rounds=3, max_calls=12, max_failures=1, max_depth=1, subtask_chars=200)
        service = FakeService([API_CONNECTION_ERROR("connection closed"), child_answer])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, units, [], [], SCHEMA, None, index, run_params)
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["splits"], 1)
        self.assertEqual(result["records"], 3, "three sub-tasks of two units each, all records kept")
        self.assertEqual(result["transient_failures"], 1)
        self.assertIn("MERGED_VALIDATION", [row["action"] for row in result["round_log"]])
        self.assertEqual(len(service.calls), 4)

    def test_a_severed_subtask_shrinks_at_the_next_depth(self):
        import re as _re

        def clean_answer(call_index, messages):
            element_id = _re.search(r"DOCX_p1_e\d{4}", messages[-1].content).group(0)
            return payload(records=[record("R1", source_anchors=[anchor(element_id)])])

        units = [{"element_id": f"DOCX_p1_e{i:04d}", "page": 1, "text": "y" * 940} for i in range(6)]
        index = {unit["element_id"]: {"element_id": unit["element_id"], "document_id": "DOCX", "text": unit["text"],
                                      "source_anchor": {"document_id": "DOCX", "element_id": unit["element_id"],
                                                        "element_type": "PARAGRAPH", "page": 1}} for unit in units}
        # depth 0 severs -> two 3000-char leaves; the first leaf severs again and must split at 1500.
        service = FakeService([API_CONNECTION_ERROR("closed"), API_CONNECTION_ERROR("closed"), clean_answer])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, units, [], [], SCHEMA, None, index,
                                   params(max_rounds=2, max_calls=20, max_failures=1, max_depth=2,
                                          subtask_chars=3000, min_subtask_chars=500))
        self.assertEqual(result["status"], "VALID", "a leaf that fits the parent budget must still be splittable")
        self.assertEqual(result["splits"], 2)
        # U10b records what each split leaf was asked; with no knowledge inputs the ledger is all-None,
        # which is the honest "no channels were built" signal rather than a zero.
        self.assertEqual(result["subtask_coverage"], {"total": 4, "recovered": 4, "empty": 0,
                                                     "leaf_directives": [None, None, None, None], "lost": []})
        sizes = [row["subtask_context_chars"] for row in result["round_log"] if row["action"] == "MERGED_VALIDATION"]
        self.assertEqual(sizes, [1500, 3000], "the budget halves per depth")

    def test_lost_subtask_makes_the_chunk_failed_instead_of_green_by_omission(self):
        import re as _re

        def clean_answer(call_index, messages):
            element_id = _re.search(r"DOCX_p1_e\d{4}", messages[-1].content).group(0)
            return payload(records=[record("R1", source_anchors=[anchor(element_id)])])

        units = [{"element_id": f"DOCX_p1_e{i:04d}", "page": 1, "text": f"unit {i} text about catalyst {i}"}
                 for i in range(6)]
        index = {unit["element_id"]: {"element_id": unit["element_id"], "document_id": "DOCX", "text": unit["text"],
                                      "source_anchor": {"document_id": "DOCX", "element_id": unit["element_id"],
                                                        "element_type": "PARAGRAPH", "page": 1}} for unit in units}
        # Call 1 severs (depth 0 -> split), call 2 answers leaf 1, every later call severs.
        service = FakeService([API_CONNECTION_ERROR("connection closed"), clean_answer,
                               API_CONNECTION_ERROR("connection closed")])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, units, [], [], SCHEMA, None, index,
                                   params(max_rounds=2, max_calls=10, max_failures=1, max_depth=1, subtask_chars=200))
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["validator_errors"], ["SUBTASKS_NOT_RECOVERED:1of3"])
        self.assertEqual(result["subtask_coverage"]["total"], 3)
        self.assertEqual(result["subtask_coverage"]["recovered"], 1)
        self.assertEqual(result["records"], 1, "only the recovered sub-task may enter the merged payload")
        self.assertEqual(len(result["subtask_coverage"]["lost"]), 2)
        self.assertIn("APIConnectionError", result["subtask_coverage"]["lost"][0]["reason"])
        merged_row = next(row for row in result["round_log"] if row["action"] == "MERGED_VALIDATION")
        self.assertEqual(merged_row["subtasks_recovered"], 1)

    def test_a_valid_chunk_made_only_of_empty_subtasks_says_so(self):
        # Nothing to validate is not the same as everything recovered: an empty leaf passes the strict
        # Validator vacuously, so coverage has to report it instead of letting the VALID read as full recall.
        units = [{"element_id": f"DOCX_p1_e{i:04d}", "page": 1, "text": f"unit {i} text about catalyst {i}"}
                 for i in range(6)]
        index = {unit["element_id"]: {"element_id": unit["element_id"], "document_id": "DOCX", "text": unit["text"],
                                      "source_anchor": {"document_id": "DOCX", "element_id": unit["element_id"],
                                                        "element_type": "PARAGRAPH", "page": 1}} for unit in units}
        service = FakeService([payload(records=[]) for _ in range(6)])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, units, [], [], SCHEMA, None, index,
                                   params(max_rounds=2, max_calls=10, max_failures=1, max_depth=1, subtask_chars=200))
        self.assertEqual(result["status"], "VALID", "an empty payload does violate no Schema rule")
        self.assertEqual(result["records"], 0)
        self.assertEqual(result["subtask_coverage"]["lost"], [])
        self.assertGreaterEqual(result["subtask_coverage"]["empty"], 1)
        self.assertEqual(result["subtasks_empty"], result["subtask_coverage"]["empty"])
        kinds = [row.get("kind") for row in result["advisory_findings"]]
        self.assertIn("EMPTY_SUBTASK_RESULT", kinds, "a VALID over empty leaves must be disclosed as partial")

    def test_split_stops_when_a_group_cannot_be_divided_further(self):
        # Mutation control on the recursion guard: one unit cannot split, so the engine must not spin.
        single = [UNITS[0]]
        run_params = params(max_rounds=2, max_calls=6, max_failures=1, max_depth=3, subtask_chars=200)
        service = FakeService([API_CONNECTION_ERROR("connection closed"), payload()])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, single, [], [], SCHEMA, None, ANCHOR_INDEX, run_params)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["splits"], 1)
        self.assertIn("SPLIT_NO_PROGRESS", [row["action"] for row in result["round_log"]])
        self.assertEqual(len(service.calls), 1, "a split that cannot shrink the group must not be retried")

    def test_truncation_is_treated_as_too_big_a_request_and_splits(self):
        script = [workflow.LLMOutputTruncated(24000, "DeepSeek-Flash", "content_length=1 chars"), payload()]
        client, service, ledger = client_for(script)
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=3, max_calls=6, max_failures=1, max_depth=2), 0)
        self.assertEqual(result["outcome"], "SPLIT_REQUIRED")
        self.assertEqual(ledger["truncations"], 1)
        self.assertEqual(len(service.calls), 1)

    def test_merge_renames_ids_and_rewrites_endpoints_without_dropping_records(self):
        first, second = payload(records=[record("R1")]), payload(records=[record("R1")])
        first["relations"] = [{"relation_id": "L1", "document_id": "DOCX", "subject_ref": "R1",
                               "predicate": "HAS_FEATURE", "object_ref": "R1", "mapping_status": "EXACT",
                               "directionality": "DIRECTED", "qualifiers": {}, "origin": "AUTHOR_STATED",
                               "information_status": "REPORTED", "source_anchors": [anchor("DOCX_p1_e0001")]}]
        merged = are.merge_payloads([first, second], "DOCX", PROFILE)
        self.assertEqual([row["record_id"] for row in merged["records"]], ["S0_R1", "S1_R1"])
        self.assertEqual(merged["relations"][0]["subject_ref"], "S0_R1")
        self.assertEqual(len(merged["records"]), 2, "nothing is deduplicated away")


class TerminalStateTests(unittest.TestCase):
    def test_chunk_never_returns_needs_review_as_a_state(self):
        broken = payload()
        broken["records"][0]["record_type"] = "NotARecordType"
        client, _, _ = client_for([broken])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=2, max_calls=4), 0)
        self.assertIn(result["outcome"], {"OK", "FAILED", "SPLIT_REQUIRED"})
        self.assertNotIn("NEEDS_REVIEW", json.dumps(result))

    def test_persistent_validation_failure_keeps_full_error_reason(self):
        broken = payload()
        broken["records"][0]["record_type"] = "NotARecordType"
        result = are.recover_chunk(CFG_LLM, FakeService([broken]), DOC, PROFILE, UNITS, [], [], SCHEMA, None,
                                   ANCHOR_INDEX, params(max_rounds=2, max_calls=5, max_depth=1))
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("record[0]_unknown_record_type:NotARecordType", result["validator_errors"])
        self.assertIn("SCHEMA_ENUM", result["error_classes"])
        self.assertEqual(result["terminal_states_allowed"], ["VALID", "FAILED"])
        self.assertGreaterEqual(len(result["attempt_log"]), 1)

    def test_call_cap_stops_the_loop_without_an_infinite_retry(self):
        broken = payload()
        broken["records"][0]["origin"] = "BAD"
        service = FakeService([broken])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, UNITS, [], [], SCHEMA, None, ANCHOR_INDEX,
                                   params(max_rounds=9, max_calls=2, max_failures=9, max_depth=0, subtask_chars=200))
        self.assertEqual(result["llm_calls"], 2)
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("CALL_CAP_REACHED", [row["action"] for row in result["round_log"]])

    def test_wall_cap_stops_the_loop_without_an_infinite_retry(self):
        broken = payload()
        broken["records"][0]["origin"] = "BAD"
        run_params = params(max_rounds=9, max_calls=9, max_failures=9, max_depth=0)
        run_params["stop_after_seconds"] = -1
        service = FakeService([broken])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, UNITS, [], [], SCHEMA, None, ANCHOR_INDEX, run_params)
        self.assertEqual(result["llm_calls"], 0, "an expired wall budget must stop before the first call")
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("WALL_CAP_REACHED", [row["action"] for row in result["round_log"]])

    def test_a_leaf_cut_off_by_a_budget_cap_names_that_cap_instead_of_plain_failed(self):
        # Live trial 8 lost three leaves with zero calls each and the ledger said only "FAILED", which is not
        # a reason: a starved leaf and a severed leaf need different next parameters, so the cap must be named.
        wall = params(max_rounds=9, max_calls=9, max_failures=9, max_depth=0)
        wall["stop_after_seconds"] = -1
        wall_result = are.recover_chunk(CFG_LLM, FakeService([payload()]), DOC, PROFILE, UNITS, [], [], SCHEMA,
                                        None, ANCHOR_INDEX, wall)
        self.assertEqual(wall_result["llm_calls"], 0)
        self.assertIn("WALL_CAP_REACHED", wall_result["subtask_coverage"]["lost"][0]["reason"])

        broken = payload()
        broken["records"][0]["origin"] = "BAD"
        call_result = are.recover_chunk(CFG_LLM, FakeService([broken]), DOC, PROFILE, UNITS, [], [], SCHEMA,
                                        None, ANCHOR_INDEX,
                                        params(max_rounds=9, max_calls=2, max_failures=9, max_depth=0,
                                               subtask_chars=200))
        self.assertEqual(call_result["llm_calls"], 2)
        self.assertIn("CALL_CAP_REACHED", call_result["subtask_coverage"]["lost"][0]["reason"])

    def test_unresolved_gap_count_is_reported_even_when_the_chunk_is_valid(self):
        # A relation the Schema cannot type may move to `unresolved`; VALID must not read as "complete".
        with_gap = payload(unresolved=[{"claim": "sample was impregnated before calcination",
                                        "reason": "NO_ALLOWED_ENDPOINT_TYPE"},
                                       {"claim": "band at 1100 cm-1", "reason": "NO_ALLOWED_ENDPOINT_TYPE"}])
        service = FakeService([with_gap])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, UNITS, [], [], SCHEMA, None, ANCHOR_INDEX,
                                   params(max_rounds=2, max_calls=4, max_failures=2, max_depth=0, subtask_chars=400))
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["unresolved"], 2)
        self.assertEqual(result["relations"], 0)

    def test_advisory_findings_do_not_delete_information_or_flip_valid_to_failed(self):
        with_finding = payload(records=[record("R1", rtype="Measurement",
                                               fields={"value": 96, "measured_quantity": "surface_area"})])
        errors = workflow.validate_payload(with_finding, ALLOWED, "DOCX", PROFILE, SCHEMA)
        findings = are.collect_findings(with_finding)
        self.assertEqual(errors, [], "the unchanged Validator is still the only gate")
        self.assertIn("VALUE_WITHOUT_UNIT", [row["kind"] for row in findings])
        self.assertIn("UNLINKED_SAMPLE_OR_CONDITION", [row["kind"] for row in findings])
        self.assertEqual(len(with_finding["records"]), 1, "a finding must not drop the record")
        self.assertEqual(with_finding["records"][0]["fields"]["value"], 96, "the engine never writes a unit itself")

    def test_a_valid_chunk_reports_its_findings_but_zero_validator_errors(self):
        with_finding = payload(records=[record("R1", rtype="Measurement",
                                               fields={"value": 96, "measured_quantity": "surface_area"})])
        result = are.recover_chunk(CFG_LLM, FakeService([with_finding]), DOC, PROFILE, UNITS, [], [], SCHEMA, None,
                                   ANCHOR_INDEX, params(max_rounds=2, max_calls=4))
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["validator_errors"], [])
        self.assertIn("VALUE_WITHOUT_UNIT", [row["kind"] for row in result["advisory_findings"]])

    def test_non_object_and_unparseable_responses_cost_a_reask_and_are_counted(self):
        client, service, ledger = client_for([[{"record_id": "R1"}], Raw("}}} not json"), payload()])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=4, max_calls=6, max_failures=2), 0)
        self.assertEqual(result["outcome"], "OK")
        self.assertEqual(ledger["parse_failures"], 2)
        self.assertEqual(len(service.calls), 3)
        self.assertEqual([row["error_type"] for row in result["rounds"] if row["action"] == "CALL_FAILED"],
                         ["NON_OBJECT_JSON:list", "UNPARSEABLE_JSON:JSONDecodeError"])


class EndpointDemotionTests(unittest.TestCase):
    """Live trial 6 died on PropertyObservation→Claim paired with HAS_VALUE and no re-ask could fix it.

    An illegal edge type is not a formatting slip, and deleting the statement would violate "不允许删除科学信息
    以制造通过", so the Schema's own `unresolved` channel carries it verbatim while the chunk stops asserting it.
    """

    def test_illegal_endpoint_relation_moves_to_unresolved_verbatim(self):
        bad = payload(records=[record("R1"), record("R2", record_id="R2", rtype="Measurement", fields={})],
                      relations=[relation()])
        bad["relations"][0]["source_anchors"] = [anchor("DOCX_p1_e0002",
                                                        source_quote="BET surface area was 96 m2/g.")]
        original = json.dumps(bad["relations"][0], ensure_ascii=False, sort_keys=True)
        errors = workflow.validate_payload(bad, ALLOWED, "DOCX", PROFILE, SCHEMA)
        self.assertIn("relation[0]_range_type_mismatch:Measurement:HAS_FEATURE", errors)
        demoted = are.demote_invalid_relations(bad, errors)
        self.assertEqual(demoted, [{"relation_id": "L1", "predicate": "HAS_FEATURE",
                                    "endpoints": ["CharacterizationProcess", "Measurement"],
                                    "merged_into_existing_unresolved": False}])
        self.assertEqual(bad["relations"], [])
        self.assertEqual(json.dumps(bad["unresolved"][0]["relation"], ensure_ascii=False, sort_keys=True), original,
                         "the demoted edge is kept byte-for-byte, not summarised away")
        self.assertEqual(bad["unresolved"][0]["reason"], "ENDPOINT_TYPE_MISMATCH_DEMOTED")
        self.assertEqual(bad["unresolved"][0]["claim_text"], "BET surface area was 96 m2/g.")

    def test_legal_relation_is_never_demoted(self):
        good = payload(records=[record("R1"), record("R2", record_id="R2", rtype="CharacterizationFeature", fields={})],
                       relations=[relation()])
        errors = workflow.validate_payload(good, ALLOWED, "DOCX", PROFILE, SCHEMA)
        self.assertEqual(errors, [])
        self.assertEqual(are.demote_invalid_relations(good, errors), [])
        self.assertEqual(len(good["relations"]), 1)
        self.assertEqual(good["unresolved"], [])

    def test_non_endpoint_errors_are_not_demoted_into_a_fake_pass(self):
        bad = payload(records=[record("R1"), record("R2", record_id="R2", rtype="CharacterizationFeature", fields={})],
                      relations=[relation(origin="BAD_ORIGIN")])
        errors = workflow.validate_payload(bad, ALLOWED, "DOCX", PROFILE, SCHEMA)
        self.assertEqual(errors, ["relation[0]_invalid_origin"])
        self.assertEqual(are.demote_invalid_relations(bad, errors), [])
        self.assertEqual(len(bad["relations"]), 1, "only an endpoint type mismatch is eligible for demotion")

    def test_repeated_illegal_edge_ends_valid_with_the_statement_recorded(self):
        stuck = payload(records=[record("R1"), record("R2", record_id="R2", rtype="Measurement", fields={})],
                        relations=[relation()])
        client, service, _ = client_for([stuck, stuck, stuck])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=2), 0)
        self.assertEqual(result["outcome"], "OK", "an edge the Schema forbids must not block the chunk forever")
        self.assertEqual(len(service.calls), 2, "the model is re-asked first; demotion is the last resort")
        self.assertEqual([row["record_id"] for row in result["payload"]["records"]], ["R1", "R2"])
        self.assertEqual(result["payload"]["relations"], [])
        self.assertEqual(len(result["payload"]["unresolved"]), 1)
        row = [entry for entry in result["rounds"] if entry["action"] == "DEMOTED_INVALID_RELATIONS"]
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["count"], 1)
        self.assertEqual(row[0]["errors_after"], 0, "the unchanged strict Validator still gates the demotion")

    def test_demotion_fills_the_entry_the_model_already_filed_instead_of_duplicating_it(self):
        stuck = payload(records=[record("R1"), record("R2", record_id="R2", rtype="Measurement", fields={})],
                        relations=[relation()],
                        unresolved=[{"relation_id": "L1", "claim_text": "BET surface area was 96 m2/g."}])
        client, service, _ = client_for([stuck, stuck])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=2), 0)
        self.assertEqual(result["outcome"], "OK")
        unresolved = result["payload"]["unresolved"]
        self.assertEqual(len(unresolved), 1, "the gap is listed once")
        self.assertEqual(unresolved[0]["claim_text"], "BET surface area was 96 m2/g.", "the model's wording survives")
        self.assertEqual(unresolved[0]["reason"], "ENDPOINT_TYPE_MISMATCH_DEMOTED")
        self.assertEqual(unresolved[0]["relation"]["relation_id"], "L1")

    def test_demotion_matches_the_entry_the_model_keyed_by_original_relation_id(self):
        # Live evidence (trial 9, run recovery_run_20261204T111204Z): the model writes `original_relation_id`,
        # the engine writes `relation_id`, and the old lookup only knew the latter, so one gap was filed twice.
        stuck = payload(records=[record("R1"), record("R2", record_id="R2", rtype="Measurement", fields={})],
                        relations=[relation()],
                        unresolved=[{"original_relation_id": "L1",
                                     "claim_text": "BET surface area was 96 m2/g.",
                                     "attempted_predicate": "HAS_VALUE"}])
        client, service, _ = client_for([stuck, stuck])
        result = are.recover_unit_group(client, DOC, PROFILE, UNITS, [], [], SCHEMA, None, SCHEMA_VERSION,
                                        budget(max_rounds=2), 0)
        self.assertEqual(result["outcome"], "OK")
        unresolved = result["payload"]["unresolved"]
        self.assertEqual(len(unresolved), 1, "the same claim must not appear under two spellings of the id")
        self.assertEqual(unresolved[0]["claim_text"], "BET surface area was 96 m2/g.")
        self.assertEqual(unresolved[0]["relation"]["relation_id"], "L1")


class UntrustedPayloadShapeTests(unittest.TestCase):
    """Live trial 4 died here: the model returned `"predicate": {"id": ...}` and the advisory layer
    did `predicate in {...}`, so a TypeError aborted the chunk after a call had already been paid for."""

    def test_object_shaped_fields_produce_no_finding_instead_of_raising(self):
        hostile = payload(records=[record("R1", rtype={"name": "Measurement"},
                                         fields={"value": 96, "measured_quantity": "surface_area"})],
                          relations=[{"relation_id": "L1", "document_id": "DOCX",
                                      "subject_ref": {"record_id": "R1"}, "predicate": {"id": "HAS_FEATURE"},
                                      "object_ref": ["R1"], "mapping_status": "EXACT", "directionality": "DIRECTED",
                                      "qualifiers": {}, "origin": "AUTHOR_STATED", "information_status": "REPORTED",
                                      "source_anchors": []}])
        hostile["records"][0]["record_id"] = {"id": "R1"}
        findings = are.collect_findings(hostile)
        self.assertIsInstance(findings, list)
        self.assertIn("VALUE_WITHOUT_UNIT", [row["kind"] for row in findings])

    def test_chunk_loop_ends_in_a_terminal_state_instead_of_propagating_the_crash(self):
        hostile = payload(records=[record("R1", rtype="Measurement", fields={"value": 96})],
                          relations=[{"predicate": {"id": "HAS_FEATURE"}}])
        service = FakeService([hostile, hostile, hostile])
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, UNITS, [], [], SCHEMA, None, ANCHOR_INDEX,
                                   params(max_rounds=2, max_calls=4, max_failures=2, max_depth=0, subtask_chars=400))
        self.assertIn(result["status"], {"VALID", "FAILED"})
        self.assertEqual(result["status"], "FAILED")
        self.assertTrue(result["validator_errors"], "an object-shaped predicate must be reported by the Validator")


class ErrorTaxonomyGateTests(unittest.TestCase):
    """The mapping table must cover every code the real Validator can emit."""

    def validator_error_sites(self):
        tree = ast.parse(Path(workflow.__file__).read_text(encoding="utf-8"))
        function = next(node for node in ast.walk(tree)
                        if isinstance(node, ast.FunctionDef) and node.name == "validate_payload")
        sites = []
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append":
                argument = node.args[0] if node.args else None
                pieces = [child.value for child in ast.walk(argument) if isinstance(child, ast.Constant)
                          and isinstance(child.value, str)] if argument is not None else []
                joined = "".join(pieces)
                if "_" in joined:
                    sites.append(joined)
        return sites

    def test_every_validator_error_site_is_classified(self):
        sites = self.validator_error_sites()
        self.assertGreaterEqual(len(sites), 35, "the scan must actually find the error sites")
        fragments = [fragment for _, group in are.ERROR_CLASS_RULES for fragment in group]
        unclassified = [site for site in sites if not any(fragment in site for fragment in fragments)]
        self.assertEqual(unclassified, [], f"validator codes with no recovery strategy: {unclassified}")

    def test_classify_buckets_real_historical_errors_without_unmapped_leftovers(self):
        codes = ["record[3]_unknown_record_type:<dict>", "record[0]_invalid_origin", "relation[1]_unresolved_subject:P9",
                 "relation[0]_registry_only_predicate_not_document_fact:HAS_METRIC",
                 "record[2]_missing_provenance_schema_version", "record[0]_field_instrument_must_be_string",
                 "document_id_mismatch", "duplicate_record_id:R1", "relation[0]_anchor_invalid_element_type",
                 "record[1]_unknown_element_id:DOCX_p9_e9999", "relation[2]_domain_type_mismatch:Measurement:MEASURES"]
        buckets = are.classify_errors(codes)
        self.assertNotIn("UNMAPPED_VALIDATOR_ERROR", buckets)
        self.assertEqual(buckets["SCHEMA_ENUM"][0], codes[0])
        self.assertEqual(buckets["RELATION_ENDPOINT"], [codes[2], codes[3], codes[10]])
        self.assertEqual(buckets["IDENTITY_SHAPE"], [codes[6], codes[7]])
        self.assertEqual(buckets["EVIDENCE_ANCHOR"], [codes[8], codes[9]])

    def test_a_new_validator_code_becomes_visible_instead_of_silent(self):
        buckets = are.classify_errors(["record[0]_brand_new_check_v0_5"])
        self.assertEqual(buckets, {"UNMAPPED_VALIDATOR_ERROR": ["record[0]_brand_new_check_v0_5"]})

    def test_engine_coverage_codes_are_not_misreported_as_unknown_schema_rules(self):
        buckets = are.classify_errors(["SUBTASKS_NOT_RECOVERED:4of6", "ALL_SUBTASKS_LOST", "NO_USABLE_MODEL_RESPONSE"])
        self.assertNotIn("UNMAPPED_VALIDATOR_ERROR", buckets)
        self.assertEqual(len(buckets["RECOVERY_COVERAGE"]), 3)
        self.assertEqual(are.STRATEGY_BY_CLASS["RECOVERY_COVERAGE"], "terminal_no_further_strategy")

    def test_strategy_map_covers_the_nine_required_error_classes(self):
        required = {"SCHEMA_ENUM", "FIELD_TYPE", "MISSING_FIELD", "RELATION_ENDPOINT", "NUMBER_UNIT_MISMATCH",
                    "SAMPLE_CONDITION_LINK", "EVIDENCE_ANCHOR", "OUTPUT_TRUNCATED", "API_CONNECTION", "IDENTITY_SHAPE"}
        self.assertTrue(required <= set(are.STRATEGY_BY_CLASS), sorted(required - set(are.STRATEGY_BY_CLASS)))
        self.assertNotIn("NEEDS_REVIEW", json.dumps(are.STRATEGY_BY_CLASS))


class FailedChunkSelectionTests(unittest.TestCase):
    ORIGINAL_RUN = "llm_run_20261204T055618Z"

    def test_selection_reads_only_historical_failed_chunks_and_their_own_units(self):
        rows = are.load_failed_chunks(self.ORIGINAL_RUN)
        self.assertEqual(len(rows), 6, "S02.4b ended with exactly six failed chunks")
        for row in rows:
            chunk = row["chunk"]
            self.assertEqual(chunk["status"], "LLM_CALL_FAILED")
            self.assertTrue(chunk.get("source_units"), "recovery must reuse the chunk's own unit set")
            self.assertTrue(chunk.get("source_element_ids"))

    def test_document_filter_narrows_the_selection(self):
        self.assertTrue(all(row["chunk"]["document_id"] == "FU003"
                            for row in are.load_failed_chunks(self.ORIGINAL_RUN, "FU003")))
        self.assertEqual(are.load_failed_chunks(self.ORIGINAL_RUN, "NOPE"), [])

    def test_historical_run_files_are_opened_read_only(self):
        root = workflow.PILOT_ROOT / "output" / "llm_extractions" / self.ORIGINAL_RUN
        before = {path: path.stat().st_mtime_ns for path in root.rglob("*.json")}
        are.load_failed_chunks(self.ORIGINAL_RUN)
        self.assertEqual(before, {path: path.stat().st_mtime_ns for path in root.rglob("*.json")})


class RecoveryRunManifestTests(unittest.TestCase):
    """The empty-selection run proves the new terminal-state contract without any live call."""

    def test_manifest_publishes_only_valid_and_failed_terminals(self):
        original_run = "llm_run_20261204T055618Z"
        pointer = workflow.PILOT_ROOT / "output" / "llm_extractions" / "latest_llm_run.json"
        pointer_before = pointer.read_bytes() if pointer.exists() else None
        run = {}
        real_write_json = workflow.write_json

        def capture(path, value):
            if path.name == "run_manifest.json":
                run["path"] = path
                run["value"] = value
            real_write_json(path, value)

        with mock.patch.dict(os.environ, {"LLM_API_KEY": "structure-probe-not-a-real-key"}), \
                mock.patch.object(are, "write_json", capture):
            manifest = are.build_recovery_run(CFG, original_run, only=[("NOPE", "NOPE", "001")], params=params())
        run_dir = Path(run["path"]).parent
        self.addCleanup(shutil.rmtree, run_dir, True)
        self.assertEqual(manifest["terminal_states"], ["VALID", "FAILED"])
        self.assertEqual(manifest["ledger"], {"VALID": 0, "FAILED": 0, "planned": 0, "NEEDS_REVIEW_as_final_state": 0})
        self.assertEqual(manifest["validator"]["modified"], False)
        self.assertIn("subtasks_total", manifest["totals"])
        self.assertIn("subtasks_recovered", manifest["totals"])
        self.assertEqual(manifest["recovers_run"], original_run)
        self.assertTrue(manifest["run_id"].startswith("recovery_run_"))
        self.assertEqual(run_dir.parent, workflow.PILOT_ROOT / "output" / "auto_recovery")
        self.assertNotIn("structure-probe-not-a-real-key", json.dumps(manifest))
        self.assertEqual(pointer_before, pointer.read_bytes() if pointer.exists() else None,
                         "a recovery run must not hijack the historical run pointer")

    def test_one_aborted_chunk_does_not_take_the_rest_of_the_batch_down(self):
        # Live trial 4 lost ~597 s of gateway time and wrote no run directory because a TypeError inside one
        # chunk escaped build_recovery_run. An abort must be one FAILED row, not a vanished batch.
        def explode(*args, **kwargs):
            raise TypeError("unhashable type: 'dict'")

        run = {}
        real_write_json = workflow.write_json

        def capture(path, value):
            if path.name == "run_manifest.json":
                run["path"] = path
                run["value"] = value
            real_write_json(path, value)

        selected = [("DOC009", "characterization_measurement", "001"),
                    ("DOC009", "characterization_measurement", "002")]
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "structure-probe-not-a-real-key"}), \
                mock.patch.object(are, "recover_chunk", explode), \
                mock.patch.object(are, "write_json", capture):
            manifest = are.build_recovery_run(CFG, "llm_run_20261204T055618Z", document_filter="DOC009",
                                              only=selected, params=params())
        run_dir = Path(run["path"]).parent
        self.addCleanup(shutil.rmtree, run_dir, True)
        rows = manifest["chunks"]
        self.assertEqual(len(rows), 2, "both planned chunks must still be recorded after one aborts")
        self.assertEqual(manifest["ledger"], {"VALID": 0, "FAILED": 2, "planned": 2, "NEEDS_REVIEW_as_final_state": 0})
        for row in rows:
            self.assertTrue(row["aborted"])
            self.assertEqual(row["error_classes"], {"MODEL_PAYLOAD_SHAPE": 1})
            self.assertIn("RECOVERY_ABORTED_TypeError", row["validator_errors"][0])
            self.assertIn("unhashable type", row["traceback"])
            self.assertTrue(row["calls_unrecorded"], "the lost ledger must be declared, not reported as free")


class RecoverableChunkSelectionTests(unittest.TestCase):
    """U9b: a run in any output directory must be found, and every non-VALID chunk must be selectable."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="u9b_run_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_root = self.tmp / "output_s026" / "llm_extractions" / "llm_run_test"
        self.make_run([("characterization_measurement", "VALID"),
                       ("characterization_measurement", "LLM_CALL_FAILED"),
                       ("catalyst_composition_and_preparation", "NEEDS_REVIEW"),
                       ("reaction_performance_measurement_chain", "NOT_RUN")])

    def make_run(self, profile_status_pairs):
        for index, (profile, status) in enumerate(profile_status_pairs, start=1):
            path = self.run_root / "DOC009" / profile / f"chunk_{index:03d}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"document_id": "DOC009", "profile_id": profile,
                                        "chunk_id": f"{index:03d}", "status": status,
                                        "source_units": [{"element_id": "DOCX_p1_e0001"}],
                                        "source_element_ids": ["DOCX_p1_e0001"]}), encoding="utf-8")
        return self.run_root

    def run_relative(self):
        return str(self.run_root.relative_to(self.tmp)).replace("\\", "/")

    def test_default_selection_keeps_the_pinned_failed_only_contract(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            rows = are.load_failed_chunks(self.run_relative())
        self.assertEqual([row["chunk"]["status"] for row in rows], ["LLM_CALL_FAILED"])

    def test_recoverable_statuses_take_every_non_valid_chunk(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            rows = are.load_failed_chunks(self.run_relative(), statuses=are.RECOVERABLE_STATUSES)
        self.assertEqual(sorted(row["chunk"]["status"] for row in rows),
                         ["LLM_CALL_FAILED", "NEEDS_REVIEW", "NOT_RUN"])

    def test_valid_chunks_are_never_handed_to_recovery(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            with self.assertRaises(ValueError):
                are.load_failed_chunks(self.run_relative(), statuses=("VALID", "LLM_CALL_FAILED"))
            selected = are.load_failed_chunks(self.run_relative(), statuses=("NEEDS_REVIEW",))
            self.assertTrue(all(row["chunk"]["status"] == "NEEDS_REVIEW" for row in selected))

    def test_unknown_status_is_rejected_instead_of_selecting_nothing(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            with self.assertRaises(ValueError):
                are.load_failed_chunks(self.run_relative(), statuses=("LLM_FAILED",))  # typo-class name

    def test_missing_run_directory_is_loud_not_an_empty_selection(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            with self.assertRaises(FileNotFoundError):
                are.load_failed_chunks("output_s026/llm_extractions/llm_run_absent")

    def test_run_directory_is_resolved_from_the_pilot_root(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            self.assertEqual(are.resolve_run_root(self.run_relative()), self.run_root)

    def test_selection_reads_the_run_without_touching_it(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            before = {path: path.stat().st_mtime_ns for path in self.run_root.rglob("*.json")}
            are.load_failed_chunks(self.run_relative(), statuses=are.RECOVERABLE_STATUSES)
            self.assertEqual(before, {path: path.stat().st_mtime_ns for path in self.run_root.rglob("*.json")})


class DirectedSelectionTests(unittest.TestCase):
    """U11-c: a knowledge gap usually sits in a chunk the Validator already accepted, so status is the wrong door."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="u11c_run_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_root = self.tmp / "output_s026_u11" / "llm_extractions" / "llm_run_test"
        for index, profile in enumerate([PROFILE, "catalyst_composition_and_preparation"], start=1):
            path = self.run_root / "DOCX" / profile / f"chunk_{index:03d}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"document_id": "DOCX", "profile_id": profile, "chunk_id": f"{index:03d}",
                                        "status": "VALID", "source_units": UNITS,
                                        "source_element_ids": sorted(ALLOWED),
                                        "records": [record("R1")], "relations": [], "unresolved": []}),
                            encoding="utf-8")

    def keys(self):
        return {("DOCX", PROFILE, "001")}

    def run_relative(self):
        return str(self.run_root.relative_to(self.tmp)).replace("\\", "/")

    def test_a_valid_chunk_is_selectable_by_key_although_the_status_selector_refuses_it(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            self.assertEqual([], are.load_failed_chunks(self.run_relative()))
            rows = are.load_chunks_by_keys(self.run_relative(), self.keys())
        self.assertEqual(1, len(rows))
        self.assertEqual("VALID", rows[0]["chunk"]["status"])
        self.assertEqual(("DOCX", PROFILE, "001"), rows[0]["key"])
        self.assertTrue(rows[0]["chunk"]["source_units"], "a supplement pass must reuse the chunk's own units")

    def test_a_key_that_is_not_in_the_run_fails_loudly_instead_of_producing_an_empty_pass(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            with self.assertRaises(ValueError) as caught:
                are.load_chunks_by_keys(self.run_relative(), {("DOCX", PROFILE, "007")})
        self.assertIn("007", str(caught.exception))

    def test_reading_the_run_does_not_write_to_it(self):
        with mock.patch.object(are, "PILOT_ROOT", self.tmp):
            before = {path: path.read_bytes() for path in self.run_root.rglob("*.json")}
            are.load_chunks_by_keys(self.run_relative(), self.keys())
            self.assertEqual(before, {path: path.read_bytes() for path in self.run_root.rglob("*.json")})


class DirectedTaskFilterTests(unittest.TestCase):
    ROWS = [{"task_id": "T1", "prompt_eligible": True}, {"task_id": "T2", "prompt_eligible": True},
            {"task_id": "T3", "prompt_eligible": False}]

    def test_only_the_named_tasks_survive_and_every_other_id_is_counted_as_dropped(self):
        rows, ledger = are.filter_directed_task_rows(self.ROWS, ["T2", "T2"])
        self.assertEqual(["T2"], [row["task_id"] for row in rows])
        self.assertEqual({"enabled": True, "requested": ["T2"], "matched": ["T2"], "unplanned": [],
                          "dropped": ["T1", "T3"]}, ledger)

    def test_an_id_the_plan_never_planned_is_reported_as_unplanned_not_silently_ignored(self):
        rows, ledger = are.filter_directed_task_rows(self.ROWS, ["T1", "T9"])
        self.assertEqual(["T1"], [row["task_id"] for row in rows])
        self.assertEqual(["T9"], ledger["unplanned"])

    def test_no_request_means_the_whole_profile_plan_stays_in_scope(self):
        rows, ledger = are.filter_directed_task_rows(self.ROWS, [])
        self.assertEqual(len(self.ROWS), len(rows))
        self.assertFalse(ledger["enabled"])
        self.assertEqual([], ledger["dropped"])

    def test_mutation_control_a_filter_that_kept_everything_would_hide_the_dropped_tasks(self):
        _, ledger = are.filter_directed_task_rows(self.ROWS, ["T1"])
        self.assertEqual(["T2", "T3"], ledger["dropped"],
                         "if the filter were a no-op the ledger would be empty and the gap invisible")


class DirectedMergeTests(unittest.TestCase):
    def test_first_pass_knowledge_is_kept_verbatim_and_the_union_re_runs_the_unchanged_validator(self):
        first = payload(records=[record("R1"), record("R2", rtype="CharacterizationFeature", fields={})],
                        relations=[relation()])
        supplement = payload(records=[record("R9", rtype="CharacterizationProcess",
                                            surface_form="BET", canonical_label="BET")])
        merge = are.merge_supplement_payload(first, supplement, "DOCX", PROFILE, set(ALLOWED), SCHEMA)
        self.assertEqual([], merge["errors"], "the clean union must pass the same Validator the first pass passed")
        self.assertEqual(2, merge["first_pass_records"])
        self.assertEqual(1, merge["added_records"])
        self.assertEqual(2, merge["kept_first_pass_records"])
        self.assertEqual(1, merge["first_pass_relations"])
        self.assertEqual(1, merge["kept_first_pass_relations"])
        ids = {row["record_id"] for row in merge["payload"]["records"]}
        self.assertEqual({"S0_R1", "S0_R2", "S1_R9"}, ids, "both passes must be namespaced, never overwritten")
        self.assertEqual({"S0_L1"}, {row["relation_id"] for row in merge["payload"]["relations"]})
        endpoints = {(row["subject_ref"], row["object_ref"]) for row in merge["payload"]["relations"]}
        self.assertEqual({("S0_R1", "S0_R2")}, endpoints,
                         "the relation must follow its endpoints into the namespace, not dangle on the old ids")

    def test_the_inputs_are_not_mutated(self):
        first = payload()
        supplement = payload(records=[record("R9")])
        before = (json.dumps(first, sort_keys=True), json.dumps(supplement, sort_keys=True))
        are.merge_supplement_payload(first, supplement, "DOCX", PROFILE, set(ALLOWED), SCHEMA)
        self.assertEqual(before, (json.dumps(first, sort_keys=True), json.dumps(supplement, sort_keys=True)),
                         "merge_payloads namespaces in place, so a directed pass must not corrupt its source artifacts")

    def test_an_illegal_union_is_reported_instead_of_being_adopted(self):
        first = payload()
        supplement = payload(records=[record("R9", source_anchors=[anchor("DOCX_p9_e9999")])])
        merge = are.merge_supplement_payload(first, supplement, "DOCX", PROFILE, set(ALLOWED), SCHEMA)
        self.assertTrue(merge["errors"], "an anchor outside the citable set must not slip through the merge gate")


class DemotionExplanationTests(unittest.TestCase):
    def demoted(self, existing=None):
        bad = payload(records=[record("R1"), record("R2", rtype="CharacterizationFeature")],
                      relations=[relation(predicate="ACHIEVES")], unresolved=list(existing or []))
        errors = ["relation[0]_domain_type_mismatch: ACHIEVES expects CharacterizationProcess, got X"]
        are.demote_invalid_relations(bad, errors)
        return bad

    def test_a_demoted_edge_explains_the_schema_constraint_instead_of_only_naming_it(self):
        bad = self.demoted()
        entry = bad["unresolved"][0]
        self.assertEqual("ENDPOINT_TYPE_MISMATCH_DEMOTED", entry["reason"])
        self.assertTrue(str(entry.get("details", "")).strip(), "a reason code alone is not an explanation")
        for fragment in ("ACHIEVES", "CharacterizationProcess", "not an allowed"):
            self.assertIn(fragment, entry["details"])

    def test_an_unresolved_row_the_model_already_explained_keeps_its_own_wording(self):
        filed = [{"relation_id": "L1", "details": "The paper states the link but the Schema forbids the endpoints."}]
        entry = self.demoted(existing=filed)["unresolved"][0]
        self.assertEqual(filed[0]["details"], entry["details"])

    def test_mutation_control_an_entry_with_no_explanation_at_all_is_still_a_red_line(self):
        entry = self.demoted()["unresolved"][0]
        self.assertTrue(any(str(entry.get(key) or "").strip()
                            for key in ("details", "detail", "note", "message", "claim_text")),
                        "the coverage ruler counts an unresolved item without text as a gap")


class DirectedPassEndToEndTests(unittest.TestCase):
    """Wire the directed channel through the real U10b tree with the LLM call stubbed out."""

    RUN = "llm_run_20261206T002338Z"
    CHUNK = ("DOC009", PROFILE, "001")

    @classmethod
    def setUpClass(cls):
        cls.cfg = {**CFG, "output_dir": "output_s026_u10b"}
        artifact = workflow.PILOT_ROOT / "output_s026_u10b" / "llm_extractions" / cls.RUN
        cls.artifact_path = artifact / cls.CHUNK[0] / cls.CHUNK[1] / "chunk_001.json"
        cls.first_pass = json.loads(cls.artifact_path.read_text(encoding="utf-8"))

    def supplement_record(self):
        row = copy.deepcopy(self.first_pass["records"][0])
        row["record_id"] = "SUP-1"
        row["surface_form"] = "Directed supplement probe"
        return row

    def outcome(self):
        return {"document_id": "DOC009", "profile_id": PROFILE, "chunk_id": "001", "status": "VALID",
                "validator_errors": [], "llm_calls": 3, "recovery_rounds": 1, "splits": 0, "truncations": 0,
                "transient_failures": 0, "parse_failures": 0, "prompt_tokens": 10, "completion_tokens": 20,
                "wall_seconds": 0.5, "subtask_coverage": {"total": 1, "recovered": 1, "empty": 0},
                "citable_element_ids": sorted(self.first_pass["citable_element_ids"]),
                "records": 1, "relations": 0, "unresolved": 0, "demoted_relations": 0, "subtasks_empty": 0,
                "round_log": [], "attempt_log": [], "advisory_findings": [], "knowledge_channels": None,
                "payload": {"document_id": "DOC009", "profile_id": PROFILE, "records": [self.supplement_record()],
                            "relations": [], "unresolved": [], "warnings": []}}

    def run_directed(self, directed, script=None):
        tmp = Path(tempfile.mkdtemp(prefix="u11c_live_shaped_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        calls = []

        def fake_recover_chunk(cfg, service, doc, profile, units, tasks, relations, schema, contract,
                               anchor_index, p, knowledge=None):
            calls.append(sorted(row["task_id"] for row in (knowledge or {}).get("task_rows", [])))
            return dict(script if script is not None else self.outcome())

        real_write_json = workflow.write_json
        written = {}

        def capture(path, value):
            if path.name.startswith("chunk_"):
                written[path.name] = value
            real_write_json(path, value)

        with mock.patch.dict(os.environ, {"LLM_API_KEY": "structure-probe-not-a-real-key"}), \
                mock.patch.object(are, "recover_chunk", fake_recover_chunk), \
                mock.patch.object(are, "write_json", capture):
            manifest = are.build_recovery_run(self.cfg, self.RUN, directed=directed, params=params(),
                                              recovery_root=str(tmp))
        return manifest, calls, written

    def test_directed_pass_asks_only_the_named_tasks_and_adopts_the_validated_union(self):
        requested = ["DOC009-ET0013", "DOC009-ET0014"]
        before = self.artifact_path.read_bytes()
        manifest, calls, written = self.run_directed({self.CHUNK: requested})
        self.assertEqual([sorted(requested)], calls, "the channels must carry exactly the directed task ids")
        row = manifest["chunks"][0]
        self.assertEqual("directed_supplement", manifest["pass_kind"])
        self.assertEqual("directed_supplement", row["pass_kind"])
        self.assertEqual(sorted(requested), row["directed_filter"]["matched"])
        self.assertTrue(row["directed_merge"]["adopted"])
        self.assertEqual(len(self.first_pass["records"]), row["directed_merge"]["kept_first_pass_records"])
        self.assertEqual("VALID", row["status"])
        self.assertEqual(len(self.first_pass["records"]) + 1, row["records"])
        self.assertEqual(len(self.first_pass["relations"]), row["relations"])
        artifact = written["chunk_001.json"]
        self.assertEqual({f"S1_{self.supplement_record()['record_id']}"},
                         {r["record_id"] for r in artifact["payload"]["records"] if r["record_id"].startswith("S1_")})
        self.assertEqual(len(self.first_pass["records"]),
                         sum(1 for r in artifact["payload"]["records"] if r["record_id"].startswith("S0_")))
        self.assertEqual({f"S0_{row['record_id']}" for row in self.first_pass["records"]},
                         {row["record_id"] for row in artifact["payload"]["records"]
                          if row["record_id"].startswith("S0_")},
                         "a supplement must not cost the run one record the first pass already earned")
        self.assertEqual(manifest["directed"]["adopted_merges"], 1)
        self.assertEqual(manifest["directed"]["requested_task_ids"], sorted(requested))
        self.assertEqual(manifest["totals"]["supplement_added_records"], 1)
        self.assertEqual(before, self.artifact_path.read_bytes(), "the historical run must stay byte-identical")
        self.assertNotIn("structure-probe-not-a-real-key", json.dumps(manifest))

    def test_a_supplement_that_breaks_the_gate_is_not_adopted_and_the_chunk_stays_FAILED(self):
        broken = self.outcome()
        broken["payload"]["records"][0]["source_anchors"] = [{"document_id": "DOC009",
                                                              "element_id": "DOC009_p99_e9999",
                                                              "element_type": "PARAGRAPH", "page": 99,
                                                              "locator": "page:99", "source_quote": None}]
        manifest, _, written = self.run_directed({self.CHUNK: ["DOC009-ET0013"]}, script=broken)
        row = manifest["chunks"][0]
        self.assertFalse(row["directed_merge"]["adopted"])
        self.assertEqual("FAILED", row["status"])
        self.assertTrue(row["directed_merge"]["merged_errors"])
        self.assertIn("MERGED_PAYLOAD_REJECTED", row["validator_errors"][0])
        # The un-adopted union is kept for forensics only; the payload a reader would count stays the supplement alone.
        self.assertNotIn("merged_preview_payload", row, "the manifest row must not carry a second payload body")
        self.assertIn("merged_preview_payload", written["chunk_001.json"])
        self.assertEqual(0, sum(1 for r in written["chunk_001.json"]["payload"]["records"]
                                if r["record_id"].startswith("S0_")))

    def test_an_unplanned_task_id_fails_the_chunk_loudly_and_makes_no_call(self):
        manifest, calls, written = self.run_directed({self.CHUNK: ["DOC009-ET9999"]})
        row = manifest["chunks"][0]
        self.assertEqual([], calls, "an id the plan does not contain must not trigger a smaller request")
        self.assertEqual(0, row["llm_calls"])
        self.assertEqual("FAILED", row["status"])
        self.assertIn("DIRECTED_TASK_IDS_NOT_PLANNED:DOC009-ET9999", row["validator_errors"][0])
        self.assertEqual(["DOC009-ET9999"], row["directed_filter"]["unplanned"])
        self.assertEqual(manifest["directed"]["chunks_without_llm_call"], 1)
        self.assertEqual(manifest["directed"]["unplanned_task_ids"], ["DOC009-ET9999"])
        self.assertEqual("FAILED", written["chunk_001.json"]["status"], "the gap needs a file, not only a ledger row")

    def test_a_key_that_is_not_in_the_run_stops_the_pass_before_any_call(self):
        tmp = Path(tempfile.mkdtemp(prefix="u11c_missing_key_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "structure-probe-not-a-real-key"}), \
                mock.patch.object(are, "recover_chunk", mock.Mock(side_effect=AssertionError("no call allowed"))):
            with self.assertRaises(ValueError):
                are.build_recovery_run(self.cfg, self.RUN, directed={("DOC009", PROFILE, "088"): ["DOC009-ET0013"]},
                                       params=params(), recovery_root=str(tmp))

    def test_directed_mode_refuses_the_status_selectors_it_does_not_use(self):
        tmp = Path(tempfile.mkdtemp(prefix="u11c_conflict_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "structure-probe-not-a-real-key"}):
            with self.assertRaises(ValueError):
                are.build_recovery_run(self.cfg, self.RUN, directed={self.CHUNK: ["DOC009-ET0013"]},
                                       document_filter="DOC009", params=params(), recovery_root=str(tmp))

    def test_a_status_recovery_run_is_labelled_as_something_else(self):
        tmp = Path(tempfile.mkdtemp(prefix="u11c_status_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.dict(os.environ, {"LLM_API_KEY": "structure-probe-not-a-real-key"}):
            manifest = are.build_recovery_run(self.cfg, self.RUN, only=[("NOPE", "NOPE", "001")],
                                              params=params(), recovery_root=str(tmp))
        self.assertEqual("status_recovery", manifest["pass_kind"])
        self.assertIsNone(manifest["directed"])
        self.assertEqual(["LLM_CALL_FAILED", "NEEDS_REVIEW", "NOT_RUN"], manifest["recoverable_statuses"])
        self.assertEqual({"VALID": 0, "FAILED": 0, "planned": 0, "NEEDS_REVIEW_as_final_state": 0},
                         manifest["ledger"])
        self.assertEqual(0, manifest["totals"]["supplement_added_records"])
        self.assertEqual(manifest["ledger"]["planned"], len(manifest["chunks"]))


if __name__ == "__main__":
    unittest.main()
