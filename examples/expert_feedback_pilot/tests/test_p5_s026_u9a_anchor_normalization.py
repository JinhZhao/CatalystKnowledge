"""Offline tests for P5-S02.6 U9a: one source-anchor rule shared by both stages.

PI ruling (§3): "修复 source_anchors：统一首次抽取与恢复阶段的 page、locator、element_id。仅从真实 IR 回填。不伪造证据位置。"

The rule lives in `pilot_llm_workflow.normalize_source_anchors` and nowhere else. These tests are organised around
the three ways the old arrangement could lie:

  * the strict Validator does not read page or locator, so a fabricated position passed silently -- therefore the
    backfill must be enforced by construction and proven here, not by the Schema;
  * the recovery engine's quote repair keyed on `source_quote` while the Schema and the prompt say `quote`, so on
    real data the branch never fired -- both aliases have to be exercised;
  * two implementations drift even while both look correct -- so the shared-rule invariant is checked statically
    (one writer of anchor positions) and behaviourally (identical output from both entry points), and the
    extraction stage is driven end-to-end with a stubbed client against the real DOC009 IR.

No LLM call and no credential: the stub stands in for the gateway, while the real frozen Schema v0.4.1 and the
real unchanged `validate_payload` do the judging.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
TOOLS = TESTS.parent / "tools"
sys.path.insert(0, str(TOOLS))

import auto_recovery_engine as are  # noqa: E402
import pilot_llm_workflow as workflow  # noqa: E402
import targeted_evidence_locator as locator  # noqa: E402

CFG = workflow.config()
SCHEMA, RUNTIME, TERMS, BY_REF, CROSSWALK = workflow.load_prompt_material(CFG)
QUOTE_FIELD = workflow.schema_anchor_quote_field(SCHEMA)
PROFILE = "characterization_measurement"

DOC_ID = "DOCX"
E_A = "DOCX_p1_e0001"
E_B = "DOCX_p2_e0007"
TEXT_A = ("The Pt/Al2O3 catalyst was characterized by XRD on a Bruker D8 diffractometer using Cu Kalpha "
          "radiation at 40 kV and 30 mA.")
TEXT_B = ("BET surface area was 96 m2/g measured by N2 physisorption, with a micropore volume of 0.04 cm3/g "
          "obtained from the t-plot method.")
PAGE_A, PAGE_B = 1, 2
LOC_A, LOC_B = "page:1/block:1", "page:2/block:7"

# Shaped like the real Document IR: a top-level `page` that is a *string* plus a `source_anchor` sub-record whose
# page is an int. The published position is the sub-record, so it must win.
IR = {"document_id": DOC_ID, "elements": [
    {"element_id": E_A, "element_type": "PARAGRAPH", "text": TEXT_A, "page": "1",
     "source_anchor": {"document_id": DOC_ID, "element_id": E_A, "element_type": "PARAGRAPH",
                        "page": PAGE_A, "locator": LOC_A}},
    {"element_id": E_B, "element_type": "PARAGRAPH", "text": TEXT_B, "page": "2",
     "source_anchor": {"document_id": DOC_ID, "element_id": E_B, "element_type": "PARAGRAPH",
                        "page": PAGE_B, "locator": LOC_B}},
    {"element_type": "PARAGRAPH", "text": "An element the IR never gave an id to."},
]}
ANCHOR_INDEX = workflow.anchor_index_from_ir(IR)
ALLOWED = {E_A, E_B}
GHOST = "DOCX_p9_e9999"

# Anchor-index builders tolerated by name. The locator predates U9a and is a read-only input for this unit (its sha
# is pinned against the U7 snapshot), so the line stays; its behaviour is pinned equal to the shared rule below.
# Adding an entry here is a decision, not a side effect of editing a file.
ANCHOR_INDEX_DEBT = {"targeted_evidence_locator.py": ("element_index",)}


def ir_position(element_id: str, index: dict | None = None) -> dict:
    return ((index or ANCHOR_INDEX).get(element_id) or {}).get("source_anchor") or {}


def anchor(element_id=E_A, **extra):
    row = {"document_id": DOC_ID, "element_id": element_id, "element_type": "PARAGRAPH"}
    row.update(extra)
    return row


def payload(*record_anchors):
    return {"records": [{"record_id": "R1", "record_type": "CATALYST_SAMPLE", "surface_form": "Pt/Al2O3",
                         "fields": {"metal": "Pt"},
                         "source_anchors": list(record_anchors) or [anchor()]}],
            "relations": [], "unresolved": [], "warnings": []}


def scientific_part(body: dict) -> str:
    """Everything outside the citation slots: fields, values, units, surface forms, endpoints, unresolved rows.

    `element_id` belongs to the citation slots, not to the science -- resolving an invented id against a verbatim
    quote is the repair U9a exists to make, and it is asserted separately.
    """
    stripped = copy.deepcopy(body)
    for row in stripped.get("records", []) + stripped.get("relations", []):
        if isinstance(row, dict):
            for item in row.get("source_anchors") or []:
                if isinstance(item, dict):
                    for key in ("page", "locator", "element_type", "document_id", "element_id"):
                        item.pop(key, None)
    return json.dumps(stripped, ensure_ascii=False, sort_keys=True)


class SharedRuleTests(unittest.TestCase):
    def test_quote_field_is_read_from_the_frozen_schema_contract(self):
        self.assertEqual(QUOTE_FIELD, "quote", "the Schema declares which anchor key carries the verbatim text")
        self.assertEqual(workflow.schema_anchor_quote_field({"pilot_payload_serialization_contract":
                                                             {"source_anchor_quote_field": "source_quote"}}),
                         "source_quote")
        self.assertEqual(workflow.schema_anchor_quote_field({}), "quote")
        self.assertEqual(workflow.schema_anchor_quote_field(None), "quote")

    def test_both_stages_produce_the_same_anchor_shape_for_the_same_input(self):
        first, second = payload(anchor(E_A), anchor(E_B)), payload(anchor(E_A), anchor(E_B))
        repairs_extract = workflow.normalize_source_anchors(first, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        repairs_recover = are.restore_anchors(second, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(repairs_extract, repairs_recover)
        self.assertEqual(json.dumps(first, ensure_ascii=False, sort_keys=True),
                         json.dumps(second, ensure_ascii=False, sort_keys=True))
        self.assertTrue(repairs_extract, "a 3-key anchor must gain the IR position on both paths")

    def test_only_one_function_in_the_repository_writes_anchor_positions(self):
        # Invariant, not preference: a second writer is how the two stages drifted apart in the first place.
        # Top-level functions only -- `normalize_source_anchors`'s own closure is part of that one rule.
        def position_keys(node) -> set[str]:
            return {key for stmt in ast.walk(node) if isinstance(stmt, ast.Assign)
                    for target in stmt.targets if isinstance(target, ast.Subscript)
                    for key in [getattr(target.slice, "value", None)]
                    if key in ("page", "locator", "element_type", "element_id")}

        writers = []
        for path in sorted(TOOLS.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
                keyed = position_keys(fn)
                if keyed:
                    writers.append((path.name, fn.name, sorted(keyed)))
            module_keys = position_keys(tree) - {key for fn in tree.body if isinstance(fn, ast.FunctionDef)
                                                 for key in position_keys(fn)}
            if module_keys:
                writers.append((path.name, "<module>", sorted(module_keys)))
        self.assertEqual({(name, fn) for name, fn, _ in writers},
                         {("pilot_llm_workflow.py", "normalize_source_anchors")},
                         f"anchor position writes found outside the shared rule: {writers}")

    def test_recovery_engine_delegates_instead_of_reimplementing(self):
        tree = ast.parse((TOOLS / "auto_recovery_engine.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "restore_anchors")
        self.assertEqual(len([n for n in ast.walk(fn) if isinstance(n, ast.Call)
                              and getattr(n.func, "id", None) == "normalize_source_anchors"]), 1)
        self.assertEqual([n for n in ast.walk(fn) if isinstance(n, ast.Assign)], [],
                         "no position writes may survive in the recovery-side wrapper")
        source = (TOOLS / "auto_recovery_engine.py").read_text(encoding="utf-8")
        self.assertIn("quote_field=schema_anchor_quote_field(schema)", source,
                      "the recovery stage must use the Schema-declared quote field, not a hardcoded alias")


class IrBackfillTests(unittest.TestCase):
    def test_page_and_locator_come_from_the_ir_sub_record_not_the_looser_top_level(self):
        body = payload(anchor(E_A))
        repairs = workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        slot = body["records"][0]["source_anchors"][0]
        self.assertEqual(slot["page"], PAGE_A, "the IR top-level page is the string '1'; the published position is 1")
        self.assertEqual(slot["locator"], LOC_A)
        self.assertIn("record[0].source_anchors[0].page_from_ir", repairs)
        self.assertIn("record[0].source_anchors[0].locator_from_ir", repairs)

    def test_a_fabricated_page_is_replaced_by_the_ir_page(self):
        body = payload(anchor(E_A, page=9999, locator="page:9999/fake"))
        repairs = workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        slot = body["records"][0]["source_anchors"][0]
        self.assertEqual((slot["page"], slot["locator"]), (PAGE_A, LOC_A))
        self.assertEqual(repairs.count("record[0].source_anchors[0].page_from_ir"), 1)

    def test_relations_are_normalized_like_records(self):
        body = payload()
        body["relations"] = [{"relation_id": "REL1", "relation_type": "HAS_PROPERTY", "source_id": "R1",
                              "target_id": "P1", "source_anchors": [anchor(E_B)]}]
        repairs = workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(body["relations"][0]["source_anchors"][0]["page"], PAGE_B)
        self.assertIn("relation[0].source_anchors[0].page_from_ir", repairs)

    def test_a_second_pass_repairs_nothing(self):
        body = payload(anchor(E_A))
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD), [])

    def test_no_position_is_written_for_an_element_the_ir_does_not_know(self):
        body = payload(anchor(GHOST))
        repairs = workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        slot = body["records"][0]["source_anchors"][0]
        self.assertNotIn("page", slot, "an unresolved citation must not acquire an invented page")
        self.assertNotIn("locator", slot)
        self.assertEqual(repairs, [f"record[0].source_anchors[0].element_id_unresolvable_left_for_reask"])

    def test_missing_element_type_and_document_id_are_completed_from_the_ir(self):
        body = payload({"element_id": E_B})
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        slot = body["records"][0]["source_anchors"][0]
        self.assertEqual(slot["element_type"], "PARAGRAPH")
        self.assertEqual(slot["document_id"], DOC_ID)
        self.assertEqual(slot["locator"], LOC_B)

    def test_an_element_without_an_ir_page_keeps_the_page_absent(self):
        index = {E_A: {"element_id": E_A, "document_id": DOC_ID, "text": TEXT_A,
                       "source_anchor": {"document_id": DOC_ID, "element_id": E_A, "element_type": "PARAGRAPH"}}}
        body = payload(anchor(E_A))
        repairs = workflow.normalize_source_anchors(body, index, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertNotIn("page", body["records"][0]["source_anchors"][0])
        self.assertNotIn("record[0].source_anchors[0].page_from_ir", repairs)

    def test_empty_index_backfills_nothing(self):
        # Mutation control: take the IR away and the rule must go inert, never inventive.
        body = payload(anchor(E_A))
        self.assertEqual(workflow.normalize_source_anchors(body, {}, ALLOWED, quote_field=QUOTE_FIELD), [])
        self.assertNotIn("page", body["records"][0]["source_anchors"][0])


class QuoteResolutionTests(unittest.TestCase):
    def test_invented_element_id_is_resolved_by_a_unique_verbatim_quote(self):
        body = payload(anchor(GHOST, **{QUOTE_FIELD: TEXT_B[:60]}))
        repairs = workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        slot = body["records"][0]["source_anchors"][0]
        self.assertEqual(slot["element_id"], E_B)
        self.assertEqual(slot["page"], PAGE_B, "a resolved element must also carry the resolved position")
        self.assertIn("record[0].source_anchors[0].element_id_resolved_by_verbatim_quote", repairs)

    def test_the_legacy_alias_repairs_even_when_the_schema_declares_quote(self):
        # The shipped prompt templates used `source_quote`; the frozen Schema says `quote`. Real data contained
        # neither, so this branch never ran in production -- it is exercised here instead of assumed.
        body = payload(anchor(GHOST, source_quote=TEXT_B[:60]))
        repairs = workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(body["records"][0]["source_anchors"][0]["element_id"], E_B)
        self.assertIn("record[0].source_anchors[0].element_id_resolved_by_verbatim_quote", repairs)

    def test_an_ambiguous_quote_does_not_pick_an_element(self):
        index = {E_A: {"element_id": E_A, "document_id": DOC_ID, "text": TEXT_A + TEXT_B,
                       "source_anchor": ir_position(E_A)},
                 E_B: {"element_id": E_B, "document_id": DOC_ID, "text": TEXT_B + TEXT_A,
                       "source_anchor": ir_position(E_B)}}
        body = payload(anchor(GHOST, **{QUOTE_FIELD: TEXT_B[:60]}))
        repairs = workflow.normalize_source_anchors(body, index, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(body["records"][0]["source_anchors"][0]["element_id"], GHOST)
        self.assertIn("record[0].source_anchors[0].element_id_unresolvable_left_for_reask", repairs)

    def test_a_short_quote_is_treated_as_coincidence_not_citation(self):
        body = payload(anchor(GHOST, **{QUOTE_FIELD: "Pt/Al2O3"}))
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(body["records"][0]["source_anchors"][0]["element_id"], GHOST)

    def test_a_non_string_or_reworded_quote_cannot_rewrite_an_element_id(self):
        for value in (None, 7, ["list"], "        ", TEXT_B[:40].upper()):
            with self.subTest(quote=repr(value)[:24]):
                body = payload(anchor(GHOST, **{QUOTE_FIELD: value}))
                workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
                self.assertEqual(body["records"][0]["source_anchors"][0]["element_id"], GHOST)

    def test_a_quote_from_outside_this_chunk_cannot_hijack_the_element_id(self):
        # text_by_element is built from the chunk's own element ids, so a quote that only exists in another
        # chunk's units must not silently relocate the citation.
        body = payload(anchor(GHOST, **{QUOTE_FIELD: TEXT_B[:60]}))
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, {E_A}, quote_field=QUOTE_FIELD)
        self.assertEqual(body["records"][0]["source_anchors"][0]["element_id"], GHOST)


class NonInterferenceTests(unittest.TestCase):
    def test_scientific_content_is_identical_before_and_after(self):
        body = payload(anchor(GHOST, **{QUOTE_FIELD: TEXT_B[:60]}), anchor(E_A, page=9999))
        body["records"][0]["fields"].update({"value": 96, "unit": "m2/g"})
        body["relations"] = [{"relation_id": "REL1", "relation_type": "HAS_PROPERTY", "source_id": "R1",
                              "target_id": "P1", "source_anchors": [anchor(E_A, page=42)]}]
        body["unresolved"] = [{"reason": "no reported calcination temperature"}]
        before = scientific_part(body)
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(scientific_part(body), before)
        self.assertEqual(body["records"][0]["fields"], {"metal": "Pt", "value": 96, "unit": "m2/g"})
        self.assertEqual(len(body["records"]), 1)
        self.assertEqual(len(body["relations"]), 1)

    def test_the_non_interference_comparator_is_load_bearing(self):
        # Positive control for the test above: a comparator that ignores the payload would pass anything.
        body = payload(anchor(E_A))
        baseline = scientific_part(body)
        touched = copy.deepcopy(body)
        touched["records"][0]["fields"]["metal"] = "Pd"
        self.assertNotEqual(scientific_part(touched), baseline)
        dropped = copy.deepcopy(body)
        dropped["records"][0]["surface_form"] = ""
        self.assertNotEqual(scientific_part(dropped), baseline)
        removed = copy.deepcopy(body)
        removed["records"] = []
        self.assertNotEqual(scientific_part(removed), baseline)

    def test_no_anchor_is_added_or_removed(self):
        body = payload(anchor(E_A), anchor(E_B))
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(len(body["records"][0]["source_anchors"]), 2)

    def test_malformed_containers_do_not_crash_the_pass(self):
        for body in ({}, {"records": None}, {"records": [None, "x"]}, {"records": [{"source_anchors": None}]},
                     {"records": [{"source_anchors": ["x", 5]}]}, {"relations": [{"source_anchors": [{}]}]}):
            with self.subTest(body=str(body)[:32]):
                self.assertIsInstance(workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED,
                                                                       quote_field=QUOTE_FIELD), list)


class AnchorIndexTests(unittest.TestCase):
    def test_index_is_keyed_by_element_id_and_skips_idless_elements(self):
        self.assertEqual(sorted(ANCHOR_INDEX), sorted([E_A, E_B]))
        self.assertEqual(workflow.anchor_index_from_ir({}), {})
        self.assertEqual(workflow.anchor_index_from_ir(None), {})

    def test_index_is_a_view_of_the_ir_and_rewrites_nothing(self):
        snapshot = json.dumps(IR, ensure_ascii=False, sort_keys=True)
        workflow.anchor_index_from_ir(IR)
        self.assertEqual(json.dumps(IR, ensure_ascii=False, sort_keys=True), snapshot)

    @staticmethod
    def inline_anchor_indexes(source: str) -> list[tuple[str, int]]:
        """Find `{element["element_id"]: element for element in ...}` re-implementations of the shared rule."""
        tree = ast.parse(source)
        owners = {}
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for node in ast.walk(fn):
                owners.setdefault(id(node), fn.name)
        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.DictComp):
                continue
            targets = {gen.target.id for gen in node.generators if isinstance(gen.target, ast.Name)}
            key, value = node.key, node.value
            if (isinstance(key, ast.Subscript) and isinstance(key.value, ast.Name)
                    and key.value.id in targets and getattr(key.slice, "value", None) == "element_id"
                    and isinstance(value, ast.Name) and value.id in targets):
                found.append((owners.get(id(node), "<module>"), node.lineno))
        return found

    def test_no_tool_rebuilds_the_anchor_index_off_the_shared_rule(self):
        # The rule itself defines the comprehension; anything else must be a *recorded* exception.
        offenders = {}
        for path in sorted(TOOLS.glob("*.py")):
            names = tuple(sorted({fn for fn, _ in self.inline_anchor_indexes(path.read_text(encoding="utf-8"))
                                  if not (path == TOOLS / "pilot_llm_workflow.py" and fn == "anchor_index_from_ir")}))
            if names:
                offenders[path.name] = names
        self.assertEqual(offenders, ANCHOR_INDEX_DEBT,
                         "a new inline anchor index means the two stages can key citations differently again; "
                         f"known exceptions: {ANCHOR_INDEX_DEBT}")

    def test_the_debt_exception_behaves_identically_to_the_shared_rule(self):
        # The locator predates this unit and is read-only here, so the line stays -- but its semantics may not drift.
        for ir in ({}, {"elements": []}, {"elements": [{"text": "no id"}]}, IR,
                   {"elements": [{"element_id": E_A, "text": TEXT_A}, {"element_id": None, "text": "x"}]}):
            with self.subTest(elements=len(ir.get("elements", []))):
                self.assertEqual(locator.element_index(ir), workflow.anchor_index_from_ir(ir))

    def test_the_inline_index_detector_is_load_bearing(self):
        # Mutation control: the pre-fix engine line must be caught, or the invariant test is decoration.
        old = 'anchor_index = {element["element_id"]: element for element in ir.get("elements", [])}'
        self.assertEqual(self.inline_anchor_indexes(old), [("<module>", 1)])
        self.assertEqual(self.inline_anchor_indexes("anchor_index = anchor_index_from_ir(ir)"), [])


class ValidatorBlindnessTests(unittest.TestCase):
    """Records why the Schema cannot be the gate for page/locator -- which makes these tests the gate."""

    def test_validator_catches_a_bad_element_id(self):
        errors = workflow.validate_payload(payload(anchor(GHOST)), ALLOWED, DOC_ID, PROFILE, SCHEMA)
        self.assertTrue(any("element_id" in error for error in errors),
                        "positive control: the anchor half the Validator does police still reports")

    def test_validator_is_indifferent_to_a_fabricated_page_and_locator(self):
        clean = workflow.validate_payload(payload(anchor(E_A)), ALLOWED, DOC_ID, PROFILE, SCHEMA)
        invented = workflow.validate_payload(payload(anchor(E_A, page=9999, locator="page:9999/fake")),
                                            ALLOWED, DOC_ID, PROFILE, SCHEMA)
        self.assertEqual([e for e in invented if "9999" in e], [],
                         "the strict Validator must not be credited with policing positions it never reads")
        self.assertEqual(invented, clean)

    def test_normalizing_a_payload_leaves_the_validator_verdict_unchanged(self):
        body = payload(anchor(E_A))
        before = workflow.validate_payload(copy.deepcopy(body), ALLOWED, DOC_ID, PROFILE, SCHEMA)
        workflow.normalize_source_anchors(body, ANCHOR_INDEX, ALLOWED, quote_field=QUOTE_FIELD)
        self.assertEqual(sorted(before), sorted(workflow.validate_payload(body, ALLOWED, DOC_ID, PROFILE, SCHEMA)),
                         "the fix must not be able to turn a failure into a pass")


class ExtractionStageWiringTests(unittest.TestCase):
    """PI §3 is a claim about the *first* pass, so the first pass runs for real -- with only the gateway stubbed."""

    stage = workflow.PILOT_ROOT / "output_s026" / "_u9a_selftest"
    run_id = "u9a_selftest"
    doc_id = "DOC009"
    pattern = re.compile(r"DOC009_p\d+_e\d+")

    @classmethod
    def setUpClass(cls):
        shutil.rmtree(cls.stage, ignore_errors=True)
        cls.stage.mkdir(parents=True)
        source = workflow.PILOT_ROOT / "output_s025"
        for name in ("preprocessing_manifest.json", "route_plan_manifest.json"):
            shutil.copy2(source / name, cls.stage / name)
        manifest = json.loads((cls.stage / "preprocessing_manifest.json").read_text(encoding="utf-8"))
        row = next(r for r in manifest["documents"] if r["document_id"] == cls.doc_id)
        cls.ir = workflow.read_json(workflow.PILOT_ROOT / row["document_ir"])
        cls.index = workflow.anchor_index_from_ir(cls.ir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.stage, ignore_errors=True)

    def model_output(self, element_ids):
        """What the model used to emit: 3-key citations, one of them with an invented element_id and a quote."""
        real_id, quoted_id = element_ids[0], element_ids[-1]
        return json.dumps({"records": [
            {"record_id": "R1", "record_type": "CATALYST_SAMPLE", "surface_form": "the sample", "fields": {},
             "source_anchors": [{"document_id": self.doc_id, "element_id": real_id, "element_type": "PARAGRAPH"}]},
            {"record_id": "R2", "record_type": "CATALYST_SAMPLE", "surface_form": "the other sample", "fields": {},
             "source_anchors": [{"document_id": self.doc_id, "element_id": f"{self.doc_id}_p9_e9999",
                                 "element_type": "PARAGRAPH",
                                 QUOTE_FIELD: self.index[quoted_id].get("text", "")[:80]}]},
        ], "relations": [], "unresolved": [], "warnings": []}, ensure_ascii=False)

    def _run(self, responder):
        # Each test replays the same run id: without clearing, `run_extraction` would resume off the previous
        # test's artifact and never consult this test's stub.
        shutil.rmtree(self.stage / "llm_extractions" / self.run_id, ignore_errors=True)
        cfg = workflow.config()
        cfg["output_dir"] = "output_s026/_u9a_selftest"
        cfg["llm"]["max_retries"] = 0

        class Response:
            def __init__(self, content):
                self.content = content
                self.usage = {"prompt_tokens": 10, "completion_tokens": 20}
                self.finish_reason = "stop"

        class StubClient:
            def __init__(self, *args, **kwargs):
                pass

            def chat(self, messages, **kwargs):
                return Response(responder(messages))

        with mock.patch.dict(os.environ, {"LLM_API_KEY": "OFFLINE-SELF-TEST-SENTINEL"}), \
                mock.patch.object(workflow, "PilotLLMClient", StubClient):
            workflow.run_extraction(cfg, document_filter=self.doc_id, max_chunks=1, resume_run_id=self.run_id)
        out = sorted((self.stage / "llm_extractions" / self.run_id).glob("*/*/*.json"))
        self.assertTrue(out, "the stubbed extraction wrote no chunk artifact -- the wiring test would be vacuous")
        return workflow.read_json(out[0])

    def prompt_text(self, messages) -> str:
        # The client hands back ChatMessage objects, not dicts, so the prompt is read out of `.content`.
        parts = []
        for message in messages:
            content = getattr(message, "content", None)
            if content is None and isinstance(message, dict):
                content = message.get("content")
            parts.append(str(content if content is not None else message))
        return "\n".join(parts)

    def chunk_ids(self, messages):
        # The sample-identity channel legitimately names units outside this chunk, so chunk membership is read from
        # the request payload itself -- the prompt text no longer answers that question.
        for message in messages:
            content = str(getattr(message, "content", message) or "")
            start = content.find("{")
            if start < 0:
                continue
            try:
                payload = json.loads(content[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("source_units"):
                ids = [unit.get("element_id") for unit in payload["source_units"] if unit.get("element_id")]
                return [i for i in dict.fromkeys(ids) if i in self.index]
        self.fail("the staged request carried no source_units payload")

    def test_first_pass_chunk_files_carry_ir_positions_and_a_normalization_ledger(self):
        def responder(messages):
            ids = self.chunk_ids(messages)
            self.assertGreaterEqual(len(ids), 2, "the chunk prompt must expose the units to the stub")
            return self.model_output(ids)

        row = self._run(responder)
        self.assertNotEqual(row["status"], "LLM_CALL_FAILED",
                            f"the stub was never reached: {row.get('error')}")
        slot = row["records"][0]["source_anchors"][0]
        reference = ir_position(slot["element_id"], self.index)
        self.assertIn(slot["element_id"], row["source_element_ids"])
        self.assertEqual(slot.get("page"), reference.get("page"), "page must equal the IR, not the model")
        self.assertEqual(slot.get("locator"), reference.get("locator"))
        ledger = row.get("anchor_normalization")
        self.assertIsInstance(ledger, dict, "the extraction stage must report what it repaired")
        self.assertEqual(ledger["source"], "document_ir")
        self.assertEqual(ledger["quote_field"], QUOTE_FIELD)
        self.assertEqual(ledger["anchors"], 2, "the ledger counts anchors, and the stub emits one per record")
        self.assertGreaterEqual(ledger["repair_count"], 2)
        self.assertEqual(len(ledger["repairs"]), min(ledger["repair_count"], 60))
        self.assertFalse(ledger["repairs_truncated"])

    def test_an_invented_element_id_is_replaced_by_a_real_unit_of_this_chunk(self):
        def responder(messages):
            return self.model_output(self.chunk_ids(messages))

        row = self._run(responder)
        self.assertNotEqual(row["status"], "LLM_CALL_FAILED",
                            f"the stub was never reached: {row.get('error')}")
        repaired = row["records"][1]["source_anchors"][0]
        self.assertNotEqual(repaired["element_id"], f"{self.doc_id}_p9_e9999")
        self.assertIn(repaired["element_id"], row["source_element_ids"],
                      "the rewrite may only land on a unit this chunk was actually given")
        self.assertEqual(repaired.get("page"), ir_position(repaired["element_id"], self.index).get("page"))
        self.assertIn(f"record[1].source_anchors[0].element_id_resolved_by_verbatim_quote",
                      row["anchor_normalization"]["repairs"])

    def test_a_failed_call_still_reports_an_empty_normalization_ledger(self):
        def responder(messages):
            raise RuntimeError("transport down")

        row = self._run(responder)
        self.assertEqual(row["status"], "LLM_CALL_FAILED")
        self.assertEqual(row["anchor_normalization"],
                         {"source": "document_ir", "quote_field": QUOTE_FIELD, "repair_count": 0, "repairs": []})

    def test_the_selftest_writes_only_inside_its_own_subtree(self):
        before = {str(p.relative_to(workflow.PILOT_ROOT)) for p in
                  (workflow.PILOT_ROOT / "output").rglob("*") if p.is_file()}
        row = self._run(lambda messages: self.model_output(self.chunk_ids(messages)))
        self.assertNotEqual(row["status"], "LLM_CALL_FAILED", f"the stub was never reached: {row.get('error')}")
        after = {str(p.relative_to(workflow.PILOT_ROOT)) for p in
                 (workflow.PILOT_ROOT / "output").rglob("*") if p.is_file()}
        self.assertEqual(before, after, "the historical `output/` baseline must not gain a file")


if __name__ == "__main__":
    unittest.main(verbosity=2)
