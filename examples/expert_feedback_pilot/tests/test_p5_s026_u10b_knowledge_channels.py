"""U10b: expert knowledge and located evidence must enter the *model request* (PI P5-S02.6 §2, §4).

U10a measured the 20 real U7 chunks and found the planner's extraction tasks and the targeted locator's
evidence in the ledger and the HTML but in 0 of 20 requests, because `build_messages` had no channel for
them. These tests pin the closed gap offline — no gateway, no credential:

  * the channel builder's scope (prompt-eligible AND chunk-relevant), its loud skip counters, its snippet
    dedup/roles/caps, and the rule that every position the model sees comes from the IR anchor index;
  * injection into the request bytes, byte-identity of the legacy (no-channel) request so U7/U8 chunks stay
    comparable, and the character accounting that keeps the 14,000 budget a measurement, not a ceiling;
  * an AST gate so no future `build_messages` call site can show tasks in a report while leaving them out of
    the request — the exact failure U10a found — plus a replay of one real DOC009 chunk.
"""

from __future__ import annotations

import ast
import copy
import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
REPO = Path(__file__).resolve().parents[3]
PILOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import auto_recovery_engine as are  # noqa: E402
import pilot_llm_workflow as workflow  # noqa: E402
import targeted_evidence_locator as tel  # noqa: E402
from schema_prompt_compiler import compile_profile_contract  # noqa: E402

CFG = workflow.config()
CFG_LLM = {"llm": {"max_context_chars_per_call": CFG["llm"]["max_context_chars_per_call"]}}
SCHEMA, RUNTIME, TERMS, BY_REF, CROSSWALK = workflow.load_prompt_material(CFG)
SCHEMA_VERSION = SCHEMA["schema_metadata"]["version"]
PROFILE = "characterization_measurement"
DOC = {"document_id": "D1", "parent_document_id": None, "path": "docs/D1.pdf"}

PARA = "The Pt/Al2O3 catalyst was prepared by impregnation of alumina and dried overnight at 110 C."
TABLE = "Sample | Pt loading | Reference\nPt/Al2O3 | 1.0 wt% | [15]"
LONG = ("Section two describes the fixed-bed reactor and the gas feeds in outline. " * 6
        + "CO conversion reached 98 percent at 220 C over the fresh catalyst. "
        + "Neighbouring paragraphs discuss the reference experiments in the same volume. " * 3)


def element(eid, kind, text, page):
    return {"element_id": eid, "element_type": kind, "text": text, "page": page,
            "source_anchor": {"document_id": "D1", "element_id": eid, "element_type": kind, "page": page,
                              "locator": f"page {page} {kind.lower()}"}}


IR = {"document_id": "D1", "parent_document_id": None,
      "elements": [element("E1", "PARAGRAPH", PARA, 1),
                   element("E2", "TABLE", TABLE, 3),
                   element("E5", "PARAGRAPH", LONG, 6)]}
ANCHOR_INDEX = workflow.anchor_index_from_ir(IR)
UNITS = [{"element_id": row["element_id"], "page": row["page"], "text": row["text"]} for row in IR["elements"]]
ALIAS_INDEX = {
    "Catalyst": [{"form": "Pt/Al2O3", "registry_family": "catalyst_type", "registry_id": "catalyst_type",
                  "term_id": "T_PT"}],
    "CatalystComponent": [{"form": "1.0 wt%", "registry_family": "component_category",
                           "registry_id": "component_category", "term_id": "T_SUP"}],
}


def route(rid, family, term_id, mentions):
    return {"route_task_id": rid, "registry_family": family, "profile_id": PROFILE,
            "vocabulary_ref": {"registry_id": family, "term_id": term_id}, "mentions": mentions}


def mention(eid, form, text):
    start = text.index(form)
    return {"surface_form": form, "source_start": start, "source_end": start + len(form),
            "source_anchor": {"document_id": "D1", "element_id": eid}}


def cand(rid, family="catalyst_type", term_id="T_PT"):
    return {"route_task_id": rid, "registry_family": family, "registry_id": family, "term_id": term_id,
            "profile_id": PROFILE}


def task(task_id, predicate, *, subject=(), object_=(), domain=("Catalyst",), rng=("CatalystComponent",),
         eligible=True, **overrides):
    row = {"task_id": f"D1-{task_id}", "task_kind": "EXPERT_CATALOG_RELATION", "rule_id": f"RULE-{task_id}",
           "canonical_predicate": predicate, "source_relation_id": f"SRC-{task_id}",
           "directionality": "DIRECTED", "predicate_layer": "STRUCTURAL", "profile_id": PROFILE,
           "task_status": "GROUNDED_BOTH_ENDPOINTS_CANDIDATE", "prompt_eligible": eligible,
           "subject_candidates": list(subject), "object_candidates": list(object_),
           "schema_domain": list(domain), "schema_range": list(rng),
           "declared_subject_families": ["catalyst_type"], "declared_object_families": ["component_category"],
           "guardrail": "A routed registry term is not evidence that this paper reports the entity. " * 8,
           "qualifier_handling": "Keep temperature, pressure and conversion basis as reported. " * 8,
           "rule_semantics": "Composition relations bind a catalyst to a reported component. " * 8,
           "endpoint_gap_note": "File the gap in unresolved when the object is absent. " * 8,
           "planner_intent": "Recover the composition link the expert catalog declares. " * 8,
           "expert_relation_guidance": ["Check the table as well as the methods paragraph."] * 20,
           "is_document_fact": False}
    row.update(overrides)
    return row


# Each T_* isolates one channel behaviour and is named in the assertions below.
T_BOTH = task("BOTH", "COMPOSED_OF", subject=[cand("R1")], object_=[cand("R2", "component_category", "T_SUP")])
T_OFF = task("OFF", "COMPOSED_OF", subject=[cand("R1")], object_=[cand("R3", "catalyst_type_metric", "T_LOAD")])
T_MISSING = task("MISSING", "COMPOSED_OF", subject=[cand("R1")], object_=[])
T_OUT = task("OUT", "COMPOSED_OF", subject=[cand("R4", "catalyst_type", "T_PT")],
             object_=[cand("R3", "catalyst_type_metric", "T_LOAD")])
T_INELIGIBLE = task("INELIGIBLE", "REPORTED_AT", subject=[cand("R1")], object_=[cand("R2")], eligible=False)
T_LONG = task("LONG", "ACHIEVES", subject=[cand("R5", "reaction_performance", "T_CONV")], object_=[cand("R1")],
              domain=("ReactionPerformance",), rng=("Catalyst",))

PLAN = {
    "document_id": "D1",
    "parent_document_id": None,
    "routes": [
        route("R1", "catalyst_type", "T_PT", [mention("E1", "Pt/Al2O3", PARA)]),
        route("R2", "component_category", "T_SUP", [mention("E1", "alumina", PARA)]),
        route("R3", "catalyst_type_metric", "T_LOAD", [mention("E2", "1.0 wt%", TABLE)]),
        route("R4", "catalyst_type", "T_PT", [mention("E2", "Pt/Al2O3", TABLE)]),
        route("R5", "reaction_performance", "T_CONV", [mention("E5", "CO conversion reached 98 percent", LONG)]),
    ],
    "extraction_task_plan": {"extraction_tasks": [T_BOTH, T_OFF, T_MISSING, T_OUT, T_INELIGIBLE, T_LONG]},
}
ALL_TASK_ROWS = PLAN["extraction_task_plan"]["extraction_tasks"]
TASKS = [row for row in ALL_TASK_ROWS if row.get("prompt_eligible")]
CHUNK = {"E1", "E5"}
TEXTS = {row["element_id"]: row["text"] for row in IR["elements"]}


def evidence_for(plan=PLAN, chunk=CHUNK):
    return tel.locate_document_evidence(plan, IR, chunk_element_ids=chunk, alias_index=ALIAS_INDEX)


def build(chunk=CHUNK, task_rows=ALL_TASK_ROWS, evidence=None, **kwargs):
    return workflow.build_knowledge_channels(task_rows, evidence_for() if evidence is None else evidence,
                                             chunk, ANCHOR_INDEX, **kwargs)


def directive(channels, suffix):
    for row in channels["task_directives"]:
        if row["task_id"] == f"D1-{suffix}":
            return row
    raise AssertionError(f"directive D1-{suffix} not built: {[r['task_id'] for r in channels['task_directives']]}")


def snippet(channels, snippet_id):
    for row in channels["evidence_snippets"]:
        if row["snippet_id"] == snippet_id:
            return row
    raise AssertionError(f"snippet {snippet_id} missing")


def payload_of(messages):
    return json.loads(messages[1].content.split("INPUT:\n", 1)[1])


def anchor(eid, **overrides):
    row = {"document_id": "D1", "element_id": eid, "element_type": "PARAGRAPH", "page": 1,
           "locator": f"page 1 {eid}", "source_quote": None}
    row.update(overrides)
    return row


def record_payload(eid="E1"):
    return {"document_id": "D1", "profile_id": PROFILE,
            "records": [{"record_id": "R1", "document_id": "D1", "record_type": "CharacterizationProcess",
                         "surface_form": "XRD", "canonical_label": None, "vocabulary_ref": None,
                         "mapping_status": "UNMAPPED_CANDIDATE", "information_status": "REPORTED",
                         "origin": "AUTHOR_STATED", "provenance": {"schema_version": SCHEMA_VERSION},
                         "fields": {}, "source_anchors": [anchor(eid)]}],
            "relations": [], "unresolved": [], "warnings": []}


class FakeService:
    """Scripted gateway stand-in that records the messages of every call."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def chat(self, messages, response_format=None):
        self.calls.append(list(messages))
        item = self.script[min(len(self.calls) - 1, len(self.script) - 1)]

        class Response:
            def __init__(self, content):
                self.content, self.finish_reason = content, "stop"
                self.usage = {"prompt_tokens": 10, "completion_tokens": 5}

        if callable(item):
            item = item(len(self.calls), messages)
        if isinstance(item, BaseException):
            raise item
        return Response(json.dumps(item, ensure_ascii=False))


class ChannelScopeTests(unittest.TestCase):
    def test_only_prompt_eligible_chunk_relevant_tasks_become_directives(self):
        channels = build()
        self.assertEqual({"D1-BOTH", "D1-OFF", "D1-MISSING", "D1-LONG"},
                         {row["task_id"] for row in channels["task_directives"]},
                         "the ineligible task and the task whose evidence never touches this chunk stay out")
        stats = channels["channel_stats"]
        self.assertEqual({"tasks_in_scope": 6, "directives": 4, "not_prompt_eligible": 1, "no_evidence_row": 0,
                          "not_relevant_to_chunk": 1},
                         {"tasks_in_scope": stats["tasks_in_scope"], "directives": stats["directives"],
                          **stats["skipped_tasks"]})
        self.assertTrue(all(row["is_document_fact"] is False for row in channels["task_directives"]))

    def test_a_task_the_locator_never_reported_is_counted_not_silently_dropped(self):
        orphan = task("ORPHAN", "COMPOSED_OF", subject=[cand("R1")], object_=[cand("R2")])
        channels = build(task_rows=ALL_TASK_ROWS + [orphan])
        self.assertEqual(1, channels["channel_stats"]["skipped_tasks"]["no_evidence_row"])
        self.assertNotIn("D1-ORPHAN", {row["task_id"] for row in channels["task_directives"]})

    def test_off_chunk_evidence_is_sent_with_traceable_position_and_a_citable_id(self):
        channels = build()
        self.assertGreaterEqual(directive(channels, "OFF")["off_chunk_anchor_count"], 1)
        self.assertGreaterEqual(channels["channel_stats"]["directives_with_off_chunk_evidence"], 1)
        off = [item for item in channels["evidence_snippets"] if not item["in_chunk"]]
        self.assertTrue(off, "an off-chunk located form must still reach the request")
        self.assertEqual({"E2"}, {item["element_id"] for item in off})
        self.assertEqual(["E2"], channels["adjacent_citable_element_ids"])
        self.assertEqual(CHUNK | {"E2"}, workflow.knowledge_citation_ids(CHUNK, channels))
        self.assertEqual(3, off[0]["page"])
        self.assertEqual("page 3 table", off[0]["locator"])
        self.assertEqual("TABLE", off[0]["element_type"])
        self.assertIn(off[0]["quote"], TEXTS["E2"])
        self.assertTrue(off[0]["verbatim"])

    def test_positions_come_from_the_ir_anchor_index_never_from_the_evidence_row(self):
        # Mutation control: a locator row that lies about its position must not be able to put that position in
        # front of the model, because the cited element_id resolves through the IR.
        tampered = copy.deepcopy(evidence_for())
        for row in tampered["tasks"]:
            for key in ("subject_evidence", "object_evidence"):
                for item in row[key]:
                    item["page"] = 99
                    item["locator"] = "page 99 hallucinated"
                    item["element_type"] = "SPECTRUM"
        channels = build(evidence=tampered)
        for item in channels["evidence_snippets"]:
            source = ANCHOR_INDEX[item["element_id"]]
            self.assertEqual(source["page"], item["page"])
            self.assertEqual(source["source_anchor"]["locator"], item["locator"])
            self.assertEqual(source["element_type"], item["element_type"])
            self.assertNotIn("hallucinated", json.dumps(item, ensure_ascii=False))

    def test_duplicate_evidence_rows_share_one_snippet_and_merge_roles(self):
        shared = task("SHARED", "COMPOSED_OF", subject=[cand("R1")], object_=[cand("R1")])
        plan = {**PLAN, "extraction_task_plan": {"extraction_tasks": [shared]}}
        channels = build(task_rows=[shared], evidence=evidence_for(plan))
        self.assertEqual(1, len(channels["evidence_snippets"]),
                         "the same element and the same window must not be sent twice for one task")
        self.assertEqual(["subject", "object"], channels["evidence_snippets"][0]["roles"])
        refs = directive(channels, "SHARED")["snippet_refs"]
        self.assertEqual(2, len(refs))
        self.assertEqual({refs[0]["snippet_id"], refs[1]["snippet_id"]},
                         {channels["evidence_snippets"][0]["snippet_id"]})

    def test_a_directive_lists_each_snippet_role_only_once(self):
        # Two routes can hit the same sentence with the same role. Sharing one snippet is correct;
        # listing the same (snippet_id, role) twice spends the per-role budget on text already in the request.
        dup_task = task("DUP", "COMPOSED_OF", subject=[cand("R1"), cand("R6")], object_=[cand("R2")])
        plan = {**PLAN,
                "routes": PLAN["routes"] + [route("R6", "catalyst_type", "T_PT", [mention("E1", "Pt/Al2O3", PARA)])],
                "extraction_task_plan": {"extraction_tasks": [dup_task]}}
        located = tel.locate_document_evidence(plan, IR, chunk_element_ids=CHUNK, alias_index=ALIAS_INDEX)
        row = next(item for item in located["tasks"] if item["task_id"] == "D1-DUP")
        self.assertGreaterEqual(len(row["subject_evidence"]), 2,
                                "the fixture needs duplicate evidence rows or the dedupe check is vacuous")
        self.assertEqual({item["element_id"] for item in row["subject_evidence"]}, {"E1"})
        channels = build(task_rows=[dup_task], evidence=located)
        refs = [(ref["snippet_id"], ref["role"]) for ref in directive(channels, "DUP")["snippet_refs"]]
        self.assertEqual(len(refs), len(set(refs)), f"a directive must not cite the same snippet twice: {refs}")
        self.assertEqual({ref["role"] for ref in directive(channels, "DUP")["snippet_refs"]},
                         {"subject", "object"}, "deduplication must not drop a role that had evidence")

    def test_the_per_role_snippet_cap_counts_distinct_snippets(self):
        # With a cap of 2, charging a duplicate row against the budget is what hides the second paragraph.
        wide = task("WIDE", "COMPOSED_OF", subject=[cand("R1"), cand("R6"), cand("R4")], object_=[cand("R2")])
        plan = {**PLAN,
                "routes": PLAN["routes"] + [route("R6", "catalyst_type", "T_PT", [mention("E1", "Pt/Al2O3", PARA)])],
                "extraction_task_plan": {"extraction_tasks": [wide]}}
        located = tel.locate_document_evidence(plan, IR, chunk_element_ids=CHUNK, alias_index=ALIAS_INDEX)
        row = next(item for item in located["tasks"] if item["task_id"] == "D1-WIDE")
        self.assertEqual([item["element_id"] for item in row["subject_evidence"]][:3], ["E1", "E1", "E2"],
                         "the cap test needs a duplicate row sitting in front of a distinct one")
        channels = build(task_rows=[wide], evidence=located, max_snippets_per_role=2)
        refs = directive(channels, "WIDE")["snippet_refs"]
        pairs = [(ref["snippet_id"], ref["role"]) for ref in refs]
        self.assertEqual(len(pairs), len(set(pairs)))
        subject_elements = {snippet(channels, ref["snippet_id"])["element_id"]
                            for ref in refs if ref["role"] == "subject"}
        self.assertEqual(subject_elements, {"E1", "E2"},
                         "a duplicate row must not spend the slot that the second paragraph needs")
        self.assertIn("object", {ref["role"] for ref in refs})

    def test_caps_drop_snippets_loudly_and_never_leave_a_dangling_reference(self):
        channels = build(max_snippets_per_chunk=1)
        self.assertEqual(1, len(channels["evidence_snippets"]))
        self.assertGreaterEqual(channels["channel_stats"]["snippets_dropped_by_cap"], 1)
        built = {row["snippet_id"] for row in channels["evidence_snippets"]}
        for row in channels["task_directives"]:
            for ref in row["snippet_refs"]:
                self.assertIn(ref["snippet_id"], built, "a directive may not cite a snippet the cap removed")
        per_role = build(max_snippets_per_role=1)
        self.assertLessEqual(max(len(row["snippet_refs"]) for row in per_role["task_directives"]), 3,
                            "subject, object and one missing endpoint is the ceiling at a per-role cap of 1")

    def test_every_snippet_reference_resolves_and_every_snippet_is_used(self):
        channels = build()
        built = {row["snippet_id"] for row in channels["evidence_snippets"]}
        referenced = {ref["snippet_id"] for row in channels["task_directives"] for ref in row["snippet_refs"]}
        self.assertEqual(built, referenced, "an unused snippet would be prompt bytes nobody asked for")

    def test_directive_carries_expert_terms_surface_forms_and_bounded_guidance(self):
        channels = build()
        row = directive(channels, "BOTH")
        self.assertEqual("RULE-BOTH", row["rule_id"])
        self.assertEqual("COMPOSED_OF", row["predicate"])
        self.assertEqual(["Catalyst"], row["subject_types"])
        self.assertEqual(["CatalystComponent"], row["object_types"])
        self.assertEqual(["catalyst_type"], row["declared_subject_families"])
        self.assertEqual(["catalyst_type:T_PT"], row["subject_expert_terms"])
        self.assertEqual(["component_category:T_SUP"], row["object_expert_terms"])
        self.assertIn("Pt/Al2O3", row["subject_surface_forms"])
        self.assertIn("alumina", row["object_surface_forms"])
        self.assertEqual("GROUNDED_BOTH_ENDPOINTS_CANDIDATE", row["task_status"])
        self.assertEqual(tel.EVIDENCE_STATUS_COMPLETE, row["evidence_status"])
        for key, limit in workflow.GUIDANCE_TEXT_CHARS.items():
            if key in row["guidance"]:
                self.assertLessEqual(len(row["guidance"][key]), limit, key)
        self.assertIn("guardrail", row["guidance"])
        self.assertEqual(8, len(row["expert_relation_guidance"]))
        self.assertTrue(all(len(item) <= 120 for item in row["expert_relation_guidance"]))

    def test_a_located_missing_endpoint_becomes_a_citable_snippet_with_its_role(self):
        channels = build()
        row = directive(channels, "MISSING")
        self.assertEqual(["object"], row["missing_endpoint_roles"])
        self.assertIn("1.0 wt%", row["located_missing_surface_forms"])
        roles = {ref["role"] for ref in row["snippet_refs"]}
        self.assertIn("missing_object", roles)
        for ref in row["snippet_refs"]:
            if ref["role"] == "missing_object":
                item = snippet(channels, ref["snippet_id"])
                self.assertEqual("E2", item["element_id"])
                self.assertFalse(item["in_chunk"])

    def test_a_long_element_is_quoted_around_the_matched_form_and_stays_verbatim(self):
        channels = build()
        row = directive(channels, "LONG")
        refs = [snippet(channels, ref["snippet_id"]) for ref in row["snippet_refs"]]
        windowed = [item for item in refs if item["element_id"] == "E5"]
        self.assertTrue(windowed)
        self.assertGreater(len(TEXTS["E5"]), workflow.SNIPPET_QUOTE_CHARS, "the fixture must really need a window")
        for item in windowed:
            self.assertLessEqual(len(item["quote"]), workflow.SNIPPET_QUOTE_CHARS)
            self.assertIn(item["quote"], TEXTS["E5"], "the quote must be verbatim IR text")
            self.assertIn(item["matched_form"], item["quote"],
                          "a window that loses the matched form cannot support the citation it invites")


class RequestInjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = compile_profile_contract(schema=SCHEMA, runtime=RUNTIME, profile=PROFILE, tasks=[],
                                                relations=[], term_index=BY_REF, crosswalk=CROSSWALK)
        cls.channels = build()
        cls.units = [row for row in UNITS if row["element_id"] in CHUNK]

    def messages(self, channels):
        return workflow.build_messages(DOC, PROFILE, [], self.units, [], SCHEMA_VERSION, self.contract, channels)

    def test_directives_and_snippets_enter_the_request_bytes(self):
        messages = self.messages(self.channels)
        user, system = messages[1].content, messages[0].content
        payload = payload_of(messages)
        self.assertIn("expert_knowledge_task_directives_not_facts", payload)
        self.assertIn("located_evidence_snippets_not_facts", payload)
        for row in self.channels["task_directives"]:
            self.assertIn(row["task_id"], user)
            self.assertIn(row["rule_id"], user)
        for row in self.channels["evidence_snippets"]:
            self.assertIn(row["snippet_id"], user)
            # The request is JSON, so a quote containing a newline reaches the model escaped, not raw.
            self.assertIn(json.dumps(row["quote"], ensure_ascii=False)[1:-1], user)
        self.assertIn("expert_knowledge_task_directives_not_facts", system)
        self.assertIn("EVIDENCE_NOT_IN_THIS_CHUNK", system)
        self.assertIn("names both endpoints as located but not as related", system)
        self.assertTrue(user.startswith("Answer every entry in expert_knowledge_task_directives_not_facts"))

    def test_no_channel_means_byte_identical_legacy_request(self):
        baseline = [row.content for row in self.messages(None)]
        omitted = [row.content for row in workflow.build_messages(DOC, PROFILE, [], self.units, [],
                                                                 SCHEMA_VERSION, self.contract)]
        empty = [row.content for row in self.messages({})]
        empty_lists = [row.content for row in self.messages({"task_directives": [], "evidence_snippets": [],
                                                             "adjacent_citable_element_ids": [],
                                                             "channel_stats": {}})]
        for label, messages in (("argument omitted", omitted), ("None", baseline), ("empty dict", empty),
                                ("empty lists", empty_lists)):
            self.assertEqual(baseline[0], messages[0], f"{label} changed the system bytes")
            self.assertEqual(baseline[1], messages[1], f"{label} changed the user bytes")

    def test_a_channel_with_nothing_in_it_is_not_injected(self):
        messages = self.messages({"task_directives": [], "evidence_snippets": [],
                                  "adjacent_citable_element_ids": []})
        payload = payload_of(messages)
        self.assertNotIn("expert_knowledge_task_directives_not_facts", payload)
        self.assertNotIn("located_evidence_snippets_not_facts", payload)
        self.assertNotIn("EVIDENCE_NOT_IN_THIS_CHUNK", messages[0].content)

    def test_measure_request_separates_channel_chars_from_the_packed_source_budget(self):
        messages = self.messages(self.channels)
        metrics = workflow.measure_request(messages, CFG_LLM["llm"]["max_context_chars_per_call"])
        payload = payload_of(messages)
        self.assertTrue(metrics["knowledge_channel_injected"])
        self.assertEqual(metrics["task_directives_json_chars"],
                         len(json.dumps(payload["expert_knowledge_task_directives_not_facts"], ensure_ascii=False)))
        self.assertEqual(metrics["evidence_snippets_json_chars"],
                         len(json.dumps(payload["located_evidence_snippets_not_facts"], ensure_ascii=False)))
        self.assertEqual(metrics["knowledge_channel_chars"],
                         metrics["task_directives_json_chars"] + metrics["evidence_snippets_json_chars"])
        self.assertGreater(metrics["knowledge_channel_chars"], 1000)
        legacy = workflow.measure_request(self.messages(None), CFG_LLM["llm"]["max_context_chars_per_call"])
        self.assertFalse(legacy["knowledge_channel_injected"])
        self.assertEqual(0, legacy["knowledge_channel_chars"])
        # PI §3: injecting knowledge must not silently shrink what the 14,000 budget measures, and it must not
        # be squeezed inside it either — the channels add bytes on top of the same packed source units.
        self.assertEqual(legacy["context_budget_chars_used"], metrics["context_budget_chars_used"])
        self.assertEqual(legacy["source_units_json_chars"], metrics["source_units_json_chars"])
        self.assertGreater(metrics["request_total_chars"], legacy["request_total_chars"])
        self.assertIn("PI P5-S02.6", metrics["context_budget_semantics"])

    def test_citation_ids_never_widen_without_a_snippet(self):
        self.assertEqual(CHUNK, workflow.knowledge_citation_ids(CHUNK, None))
        self.assertEqual(CHUNK, workflow.knowledge_citation_ids(CHUNK, {"adjacent_citable_element_ids": []}))
        self.assertEqual(CHUNK, workflow.knowledge_citation_ids(CHUNK, build(chunk={"E1", "E2", "E5"})),
                         "a chunk element is never 'adjacent' to itself")


class CallSiteGateTests(unittest.TestCase):
    """PI §2 forbids showing tasks and evidence in a ledger while leaving them out of the request."""

    def test_every_build_messages_call_site_passes_the_channel_argument(self):
        sites = []
        for path in (TOOLS / "pilot_llm_workflow.py", TOOLS / "auto_recovery_engine.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "build_messages":
                    sites.append(f"{path.name}:{node.lineno}")
                    self.assertGreaterEqual(len(node.args), 8,
                                            f"{path.name}:{node.lineno} sends no knowledge channels")
                    self.assertNotIn("evidence", {keyword.arg for keyword in node.keywords})
        self.assertGreaterEqual(len(sites), 2, f"the gate found only {sites}; it would pass vacuously")

    def test_both_stages_share_one_channel_implementation(self):
        defined = {path.name: {node.name for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                               if isinstance(node, ast.FunctionDef)}
                   for path in (TOOLS / "pilot_llm_workflow.py", TOOLS / "auto_recovery_engine.py")}
        self.assertIn("build_knowledge_channels", defined["pilot_llm_workflow.py"])
        self.assertNotIn("build_knowledge_channels", defined["auto_recovery_engine.py"],
                         "the recovery stage must import the one builder, not fork a second implementation")
        engine = (TOOLS / "auto_recovery_engine.py").read_text(encoding="utf-8")
        self.assertIn("build_knowledge_channels(", engine)
        self.assertIn("knowledge_citation_ids(", engine)


class RecoveryStageChannelTests(unittest.TestCase):
    """The recovery path replays failed chunks with the same channels, or U10b fixes only half of every run."""

    @classmethod
    def setUpClass(cls):
        cls.contract = compile_profile_contract(schema=SCHEMA, runtime=RUNTIME, profile=PROFILE, tasks=[],
                                                relations=[], term_index=BY_REF, crosswalk=CROSSWALK)
        cls.evidence = evidence_for()
        cls.knowledge = {"task_rows": ALL_TASK_ROWS, "evidence": cls.evidence}

    def params(self, **overrides):
        row = {"max_rounds": 2, "max_calls_per_chunk": 4, "max_consecutive_transport_failures": 1,
               "max_depth": 1, "subtask_max_context_chars": 900, "min_subtask_context_chars": 100,
               "request_context_chars": 9000, "stop_after_seconds": None}
        row.update(overrides)
        return row

    def recover(self, units, knowledge, script):
        service = FakeService(script)
        result = are.recover_chunk(CFG_LLM, service, DOC, PROFILE, units, [], [], SCHEMA, self.contract,
                                   ANCHOR_INDEX, self.params(), knowledge=knowledge)
        return service, result

    def test_recovery_sends_the_same_channels_as_the_extraction_stage(self):
        units = [row for row in UNITS if row["element_id"] in CHUNK]
        service, result = self.recover(units, self.knowledge, [record_payload()])
        expected = workflow.build_knowledge_channels(ALL_TASK_ROWS, self.evidence,
                                                    {row["element_id"] for row in units}, ANCHOR_INDEX)
        direct = workflow.build_messages(DOC, PROFILE, [], units, [], SCHEMA_VERSION, self.contract, expected)
        self.assertEqual(direct[0].content, service.calls[0][0].content,
                         "both stages must put the same knowledge in front of the model")
        self.assertEqual(direct[1].content, service.calls[0][1].content)
        self.assertEqual(expected["channel_stats"], result["knowledge_channel_stats"])
        self.assertEqual(sorted(CHUNK | {"E2"}), result["citable_element_ids"])
        self.assertEqual(sorted(CHUNK), result["source_element_ids"],
                         "the source ledger stays the chunk's own units, not the widened citation set")
        self.assertEqual("VALID", result["status"])
        self.assertTrue(result["request_metrics"]["knowledge_channel_injected"])

    def test_recovery_without_knowledge_inputs_stays_on_the_legacy_bytes(self):
        units = [row for row in UNITS if row["element_id"] in CHUNK]
        service, result = self.recover(units, None, [record_payload()])
        self.assertNotIn("expert_knowledge_task_directives_not_facts", payload_of(service.calls[0]))
        self.assertIsNone(result["knowledge_channels"])
        self.assertIsNone(result["knowledge_channel_stats"])
        self.assertEqual(sorted(CHUNK), result["citable_element_ids"],
                         "with no channels nothing may be citable beyond the chunk")

    def test_a_citation_outside_the_chunk_is_accepted_only_because_its_text_was_sent(self):
        units = [row for row in UNITS if row["element_id"] in CHUNK]
        cited = record_payload("E2")
        service, result = self.recover(units, self.knowledge, [cited])
        self.assertEqual("VALID", result["status"], "E2 is citable because its verbatim snippet is in the request")
        self.assertIn("E2", result["citable_element_ids"])
        without = self.recover(units, None, [cited])[1]
        self.assertEqual("FAILED", without["status"],
                         "the same anchor must fail once the evidence channel is not there: no green by widening")

    def test_every_request_describes_only_the_elements_it_was_sent(self):
        import re as regex

        def answer(call_index, messages):
            element_id = regex.search(r'"element_id": "(E\d)"', messages[1].content).group(1)
            return record_payload(element_id)

        service, result = self.recover(list(UNITS), self.knowledge, [
            type("APIConnectionError", (RuntimeError,), {})(), answer, answer, answer, answer])
        self.assertGreater(result["splits"], 0, "the fixture must actually exercise the split path")
        self.assertEqual(2, len({tuple(sorted(row["element_id"] for row in payload_of(call)["source_units"]))
                                 for call in service.calls}) - 1,
                         "the parent request plus two distinct leaf requests")
        for call in service.calls:
            payload = payload_of(call)
            sent = {row["element_id"] for row in payload["source_units"]}
            self.assertTrue(sent)
            for row in payload.get("located_evidence_snippets_not_facts", []):
                self.assertEqual(row["in_chunk"], row["element_id"] in sent,
                                 "an in_chunk flag inherited from the parent would misdescribe the child request")
            for row in payload.get("expert_knowledge_task_directives_not_facts", []):
                for ref in row["snippet_refs"]:
                    self.assertIn(ref["snippet_id"], {item["snippet_id"]
                                                      for item in payload["located_evidence_snippets_not_facts"]})
        self.assertEqual([5, 1], result["subtask_coverage"]["leaf_directives"],
                         "the [E1,E2] leaf re-asks the four paragraph/table tasks plus the performance task whose "
                         "catalyst endpoint is in that leaf, while the [E5] leaf is asked only about performance")


class RealDocumentReplayTests(unittest.TestCase):
    """Synthetic fixtures cannot prove the real chunks work: replay a real DOC009 chunk end to end."""

    @classmethod
    def setUpClass(cls):
        cls.prep = workflow.read_json(PILOT / "output_s025" / "preprocessing_manifest.json")
        cls.by_doc = {row["document_id"]: row for row in cls.prep["documents"]}
        cls.alias_index = tel.build_endpoint_alias_index(SCHEMA, TERMS)
        cls.max_chars = CFG["llm"]["max_context_chars_per_call"]

    def replay(self, document_id, profile, chunk_index=0):
        doc = self.by_doc[document_id]
        plan = workflow.read_json(PILOT / "output_s025" / "route_plans" / f"{document_id}_route_plan.json")
        ir = workflow.read_json(PILOT / doc["document_ir"])
        texts = {row["element_id"]: str(row.get("text", "")) for row in ir.get("elements", [])}
        anchor_index = workflow.anchor_index_from_ir(ir)
        contexts = workflow.build_profile_contexts(doc, plan, ir, BY_REF, CFG)
        self.assertIn(profile, contexts, f"{document_id} has no {profile} context")
        task_rows = [row for row in plan["extraction_task_plan"]["extraction_tasks"]
                     if row.get("profile_id") == profile]
        plan_for_profile = {**plan, "extraction_task_plan": {**plan["extraction_task_plan"],
                                                             "extraction_tasks": task_rows}}
        units = workflow.make_chunks(contexts[profile], self.max_chars)[chunk_index]
        allowed = {row["element_id"] for row in units}
        evidence = tel.locate_document_evidence(plan_for_profile, ir, chunk_element_ids=allowed,
                                                alias_index=self.alias_index)
        channels = workflow.build_knowledge_channels(task_rows, evidence, allowed, anchor_index)
        tasks = workflow.filter_route_tasks_for_chunk(contexts[profile]["route_tasks"], allowed)
        relations = workflow.compact_relation_candidates(contexts[profile]["relation_candidates"], allowed)
        contract = compile_profile_contract(schema=SCHEMA, runtime=RUNTIME, profile=profile, tasks=tasks,
                                           relations=relations, term_index=BY_REF, crosswalk=CROSSWALK)
        messages = workflow.build_messages(doc, profile, tasks, units, relations, SCHEMA_VERSION,
                                          {key: value for key, value in contract.items()
                                           if key != "blocked_predicates"}, channels)
        return ir, texts, allowed, channels, messages

    def test_real_doc009_chunk_puts_directives_and_verbatim_evidence_in_the_request(self):
        ir, texts, allowed, channels, messages = self.replay("DOC009", PROFILE, 0)
        user = messages[1].content
        stats = channels["channel_stats"]
        self.assertGreaterEqual(stats["directives"], 1, "the real plan must produce directives or this is vacuous")
        self.assertGreaterEqual(stats["snippets"], 1, "the real locator must produce snippets or this is vacuous")
        self.assertEqual(stats["tasks_in_scope"], stats["directives"] + sum(stats["skipped_tasks"].values()))
        for row in channels["task_directives"]:
            self.assertIn(row["task_id"], user)
        for row in channels["evidence_snippets"]:
            self.assertIn(row["snippet_id"], user)
            self.assertIn(row["quote"], texts[row["element_id"]],
                          f"{row['snippet_id']} is not a verbatim slice of its IR element")
            self.assertIn(json.dumps(row["quote"], ensure_ascii=False)[1:-1], user)
            self.assertTrue(row["locator"], f"{row['snippet_id']} reaches the model without a locator")
            self.assertEqual(row["in_chunk"], row["element_id"] in allowed)
        ir_ids = {row["element_id"] for row in ir["elements"]}
        for element_id in channels["adjacent_citable_element_ids"]:
            self.assertIn(element_id, ir_ids, "a citable id must exist in this document's IR")
        self.assertEqual(0, len(allowed & set(channels["adjacent_citable_element_ids"])))
        metrics = workflow.measure_request(messages, self.max_chars)
        self.assertTrue(metrics["knowledge_channel_injected"])
        self.assertGreater(metrics["request_total_chars"], metrics["context_budget_chars_used"],
                           "the channels must be additive to the packed budget, not squeezed into it")

    def test_replay_is_deterministic_and_survives_a_second_read_of_the_same_chunk(self):
        first = self.replay("DOC009", PROFILE, 0)
        second = self.replay("DOC009", PROFILE, 0)
        self.assertEqual(json.dumps(first[3], sort_keys=True, ensure_ascii=False),
                         json.dumps(second[3], sort_keys=True, ensure_ascii=False))
        self.assertEqual(first[4][0].content, second[4][0].content)
        self.assertEqual(first[4][1].content, second[4][1].content)

    def real_channels(self, document_id, profile):
        plan = workflow.read_json(PILOT / "output_s025" / "route_plans" / f"{document_id}_route_plan.json")
        doc = self.by_doc[document_id]
        ir = workflow.read_json(PILOT / doc["document_ir"])
        anchor_index = workflow.anchor_index_from_ir(ir)
        task_rows = [row for row in plan["extraction_task_plan"]["extraction_tasks"] if row.get("profile_id") == profile]
        plan_for_profile = {**plan, "extraction_task_plan": {**plan["extraction_task_plan"],
                                                             "extraction_tasks": task_rows}}
        contexts = workflow.build_profile_contexts(doc, plan, ir, BY_REF, CFG)
        for units in workflow.make_chunks(contexts[profile], self.max_chars):
            allowed = {row["element_id"] for row in units}
            evidence = tel.locate_document_evidence(plan_for_profile, ir, chunk_element_ids=allowed,
                                                    alias_index=self.alias_index)
            channels = workflow.build_knowledge_channels(task_rows, evidence, allowed, anchor_index)
            yield {row["task_id"] for row in task_rows}, channels

    def test_real_plan_task_ids_are_either_sent_or_named_in_every_chunk(self):
        named_anywhere = set()
        chunks = 0
        for document_id in ("DOC009", "FU003", "FU001"):
            plan = workflow.read_json(PILOT / "output_s025" / "route_plans" / f"{document_id}_route_plan.json")
            profiles = sorted({row.get("profile_id") for row in plan["extraction_task_plan"]["extraction_tasks"]})
            for profile in profiles:
                for planned, channels in self.real_channels(document_id, profile):
                    if not planned:
                        continue
                    chunks += 1
                    stats = channels["channel_stats"]
                    ids = stats["skipped_task_ids"]
                    sent = {row["task_id"] for row in channels["task_directives"]}
                    self.assertEqual(planned, sent | set().union(*ids.values()),
                                     f"{document_id}/{profile} loses planned tasks between sent and named")
                    self.assertEqual(stats["tasks_in_scope"], len(planned))
                    for reason, values in ids.items():
                        self.assertEqual(stats["skipped_tasks"][reason], len(values), f"{reason} count/id disagree")
                    self.assertEqual(0, len(sent & {t for v in ids.values() for t in v}),
                                     "a task may not be both sent and skipped")
                    named_anywhere |= set().union(*ids.values())
        self.assertGreaterEqual(chunks, 10, "the replay must cover the pilot's real chunks")
        self.assertGreaterEqual(len(named_anywhere), 10,
                                "the aggregate universe must actually contain named skips")

    def test_mutation_control_removing_a_named_id_breaks_the_universe(self):
        # FU001/catalyst chunk 1 is the real chunk that skips the most tasks, so the control is not synthetic.
        for planned, channels in self.real_channels("FU001", "catalyst_composition_and_preparation"):
            ids = channels["channel_stats"]["skipped_task_ids"]
            skipped = {task_id for values in ids.values() for task_id in values}
            if not skipped:
                continue
            sent = {row["task_id"] for row in channels["task_directives"]}
            self.assertEqual(planned, sent | skipped)
            dropped = sorted(skipped)[0]
            incomplete = sent | {task_id for task_id in skipped if task_id != dropped}
            self.assertNotEqual(planned, incomplete, "an unnamed skipped task must be detectable, not absorbed")
            self.assertEqual({dropped}, planned - incomplete)
            return
        self.fail("no FU001 catalyst chunk skips a planned task, so the control has nothing to mutate")


class SkippedTaskEnumerationTests(unittest.TestCase):
    """U11-b: the sixth coverage state has to be enumerable by id, not only by count."""

    def setUp(self):
        self.channels = build()
        self.stats = self.channels["channel_stats"]
        self.ids = self.stats["skipped_task_ids"]

    def test_every_skipped_reason_names_its_tasks_and_the_names_match_the_counts(self):
        self.assertEqual(set(self.stats["skipped_tasks"]), set(self.ids))
        for reason, count in self.stats["skipped_tasks"].items():
            self.assertEqual(count, len(self.ids[reason]), f"{reason} count and id list disagree")

    def test_names_and_directives_partition_the_planned_universe(self):
        planned = [row["task_id"] for row in ALL_TASK_ROWS]
        sent = [row["task_id"] for row in self.channels["task_directives"]]
        skipped = [task_id for values in self.ids.values() for task_id in values]
        self.assertEqual(len(planned), len(set(planned)), "the fixture must not plan a task twice")
        self.assertEqual(set(planned), set(sent) | set(skipped))
        self.assertEqual(0, len(set(sent) & set(skipped)), "a task cannot be both sent and skipped")
        self.assertEqual(len(skipped), len(set(skipped)), "no task may be blamed on two skip reasons")
        self.assertEqual(len(planned), self.stats["tasks_in_scope"])

    def test_each_reason_carries_the_task_the_documented_rule_predicts(self):
        self.assertIn("D1-INELIGIBLE", self.ids["not_prompt_eligible"])
        self.assertIn("D1-OUT", self.ids["not_relevant_to_chunk"])
        self.assertEqual([], self.ids["no_evidence_row"],
                         "every fixture task is reported by the locator, so this bucket must stay empty")
        orphan = task("ORPHAN", "COMPOSED_OF", subject=[cand("R1")], object_=[cand("R2")])
        ids = build(task_rows=ALL_TASK_ROWS + [orphan])["channel_stats"]["skipped_task_ids"]
        self.assertEqual(["D1-ORPHAN"], ids["no_evidence_row"])

    def test_mutation_control_a_renamed_task_id_is_visible_in_the_universe(self):
        tampered = copy.deepcopy(self.channels)
        tampered["channel_stats"]["skipped_task_ids"]["not_prompt_eligible"] = ["D1-NOT-A-PLANNED-TASK"]
        planned = {row["task_id"] for row in ALL_TASK_ROWS}
        named = {row["task_id"] for row in tampered["task_directives"]} | {
            task_id for values in tampered["channel_stats"]["skipped_task_ids"].values() for task_id in values}
        self.assertNotEqual(planned, named, "the id-universe check is vacuous if a fabricated id survives it")

    def test_bookkeeping_ids_change_no_prompt_bytes(self):
        with_ids = [row.content for row in self.messages(self.channels)]
        stripped = copy.deepcopy(self.channels)
        stripped["channel_stats"].pop("skipped_task_ids")
        without = [row.content for row in self.messages(stripped)]
        self.assertEqual(with_ids, without, "skipped_task_ids is a ledger field; it must not reach the model")

    def messages(self, channels):
        contract = compile_profile_contract(schema=SCHEMA, runtime=RUNTIME, profile=PROFILE, tasks=[],
                                           relations=[], term_index=BY_REF, crosswalk=CROSSWALK)
        units = [row for row in UNITS if row["element_id"] in CHUNK]
        return workflow.build_messages(DOC, PROFILE, [], units, [], SCHEMA_VERSION, contract, channels)

    def test_mutation_control_the_same_comparison_does_notice_a_real_change(self):
        full = [row.content for row in self.messages(self.channels)]
        gutted = copy.deepcopy(self.channels)
        gutted["task_directives"] = []
        self.assertNotEqual(full, [row.content for row in self.messages(gutted)],
                            "a byte comparison that never detects anything proves nothing")


if __name__ == "__main__":
    unittest.main()
