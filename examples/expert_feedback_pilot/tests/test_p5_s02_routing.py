"""Deterministic + mutation tests for S02.1 runtime-trigger profile routing."""

from __future__ import annotations

import copy
import re
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(REPO / "src"))

import yaml  # noqa: E402

import pilot_workflow as routing  # noqa: E402

RUNTIME_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_runtime_v0_4.yaml"
SS_NMR_TRIGGER = "characterization_technique:SS_NMR"
SOLID_STATE_TEXT = "Solid-state 27Al MAS NMR spectra were recorded at 11.7 T."
SOLUTION_TEXT = "1H NMR (CDCl3, 400 MHz): delta 7.26 (s, 4H)."


def runtime_profiles():
    return yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8"))["extraction_profiles"]


class S02RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8"))
        cls.trigger_index = routing.build_trigger_profile_index(cls.runtime)
        schema = yaml.safe_load((REPO / "proposed_schemas" / "catalysis_expert_feedback_schema_v0_4.yaml").read_text(encoding="utf-8"))
        cls.templates = routing.load_template_index(schema)

    def route(self, text, trigger_index=None):
        return routing.match_candidate_technique_hits(
            text, self.trigger_index if trigger_index is None else trigger_index, self.templates)

    def test_trigger_index_is_derived_from_runtime_profiles(self):
        expected = {}
        for row in runtime_profiles():
            for trigger in row.get("trigger_ids") or []:
                expected[trigger] = row["profile_id"]
        self.assertEqual(self.trigger_index, expected)
        self.assertIn(SS_NMR_TRIGGER, self.trigger_index)

    def test_ss_nmr_specialist_profile_is_the_runtime_declaration(self):
        declared = [row["profile_id"] for row in runtime_profiles() if SS_NMR_TRIGGER in (row.get("trigger_ids") or [])]
        self.assertEqual(declared, [self.trigger_index[SS_NMR_TRIGGER]])
        self.assertIn(self.trigger_index[SS_NMR_TRIGGER], {row["profile_id"] for row in runtime_profiles()})

    def test_malformed_trigger_ids_are_ignored(self):
        index = routing.build_trigger_profile_index({"extraction_profiles": [
            {"profile_id": "p", "trigger_ids": ["no-colon-here", "  ", "family:term"]}]})
        self.assertEqual(index, {"family:term": "p"})

    def test_duplicate_trigger_across_profiles_fails_loud(self):
        mutated = copy.deepcopy(self.runtime)
        mutated["extraction_profiles"][1]["trigger_ids"] = [SS_NMR_TRIGGER]
        with self.assertRaises(ValueError):
            routing.build_trigger_profile_index(mutated)

    def test_declared_trigger_beats_family_default(self):
        profile, selection = routing.resolve_route_profile("characterization_technique", "SS_NMR", self.trigger_index)
        self.assertEqual(profile, self.trigger_index[SS_NMR_TRIGGER])
        self.assertEqual(selection, "RUNTIME_TRIGGER_ID")

    def test_undeclared_term_uses_family_default(self):
        profile, selection = routing.resolve_route_profile("characterization_technique", "XRD", self.trigger_index)
        self.assertEqual(profile, routing.PROFILE_BY_FAMILY["characterization_technique"])
        self.assertEqual(selection, "FAMILY_DEFAULT")

    def test_unknown_family_raises_instead_of_inventing_profile(self):
        with self.assertRaises(KeyError):
            routing.resolve_route_profile("not_a_registry_family", None, self.trigger_index)

    def test_solid_state_surface_form_routes_to_specialist_profile(self):
        hits = self.route(SOLID_STATE_TEXT)
        specialist = [h for h in hits if h["candidate_term_id"] == "SS_NMR"]
        self.assertEqual(len(specialist), 1)
        hit = specialist[0]
        self.assertEqual(hit["profile_id"], self.trigger_index[SS_NMR_TRIGGER])
        self.assertEqual(hit["profile_selection"], "RUNTIME_TRIGGER_ID")
        self.assertEqual(hit["matched_trigger_id"], SS_NMR_TRIGGER)
        self.assertTrue(hit["expert_trigger_declared"])
        self.assertEqual(hit["mapping_status"], "UNMAPPED_CANDIDATE")
        self.assertEqual(hit["match_method"], "CANDIDATE_TECHNIQUE_SURFACE_PATTERN")
        self.assertEqual(hit["route_status"], "ROUTED_CANDIDATE_TECHNIQUE")
        self.assertEqual(hit["surface_form"], "Solid-state 27Al MAS NMR")
        self.assertIn("chemical_shift", hit["feature_template"]["axes_or_quantities"])

    def test_solution_nmr_never_reaches_the_specialist_profile(self):
        hits = self.route(SOLUTION_TEXT)
        self.assertTrue(hits)
        self.assertEqual({h["candidate_term_id"] for h in hits}, {"NMR"})
        self.assertEqual({h["profile_id"] for h in hits}, {routing.PROFILE_BY_FAMILY["characterization_technique"]})
        self.assertEqual({h["profile_selection"] for h in hits}, {"FAMILY_DEFAULT"})

    def test_overlapping_patterns_emit_one_route_per_span(self):
        self.assertEqual(len(self.route("solid-state NMR")), 1)
        self.assertEqual(len(self.route("SS-NMR")), 1)
        self.assertEqual(len(self.route("固体核磁共振谱图")), 1)

    def test_proximity_window_does_not_span_a_sentence_boundary(self):
        hits = self.route("MAS probe. Dry samples are packed in glove boxes. The NMR spectra were referenced.")
        self.assertEqual([h["candidate_term_id"] for h in hits], ["NMR"])

    def test_chinese_and_abbreviated_surface_forms_are_equivalent(self):
        a = self.route("SS NMR")
        b = self.route("固体核磁")
        self.assertEqual([h["profile_id"] for h in a], [h["profile_id"] for h in b])
        self.assertEqual(a[0]["profile_id"], self.trigger_index[SS_NMR_TRIGGER])

    def test_mutation_removing_runtime_trigger_degrades_to_default_without_inventing_profile(self):
        hits = self.route(SOLID_STATE_TEXT, trigger_index={})
        self.assertTrue(hits)
        for hit in hits:
            self.assertFalse(hit["expert_trigger_declared"])
            self.assertIsNone(hit["matched_trigger_id"])
            self.assertEqual(hit["profile_selection"], "FAMILY_DEFAULT")
            self.assertNotIn(hit["profile_id"], set(self.trigger_index.values()))
            self.assertEqual(hit["profile_id"], routing.PROFILE_BY_FAMILY["characterization_technique"])

    def test_candidate_hits_never_claim_expert_vocabulary(self):
        for text in (SOLID_STATE_TEXT, SOLUTION_TEXT, "29Si CP/MAS NMR", "SS NMR"):
            for hit in self.route(text):
                self.assertIsNone(hit["vocabulary_ref"])
                self.assertEqual(hit["mapping_status"], "UNMAPPED_CANDIDATE")
                self.assertTrue(hit["provisional"])
                self.assertIn(hit["candidate_term_id"],
                              {spec["candidate_term_id"] for spec in routing.CANDIDATE_TECHNIQUE_TRIGGERS})

    def test_other_characterization_techniques_are_not_routed_as_nmr(self):
        self.assertEqual(self.route("X-ray diffraction (XRD) and TEM images of the fresh catalyst."), [])

    def test_spans_are_offsets_into_the_supplied_text(self):
        for hit in self.route(SOLID_STATE_TEXT):
            self.assertEqual(SOLID_STATE_TEXT[hit["source_start"]:hit["source_end"]], hit["surface_form"])


class AliasBoundaryTests(unittest.TestCase):
    """Registry aliases may only match as tokens, never inside an unrelated word.

    Before the fix the lookarounds were added only when the alias held a lower-case letter or a digit, so the
    registry aliases "TEM", "EPR", "SEM", "EDS" and "OTHER" compiled to bare IGNORECASE literals and matched
    inside "system", "represents", "assembly", "feedstocks" and "another".
    """

    EMBEDDED = [
        ("TEM", "the catalytic system reached steady state", "TEM images of the fresh catalyst"),
        ("EPR", "M56(x), where x represents the SAR", "EPR spectrum of Cu(II)"),
        ("SEM", "the supramolecular assembly was dried", "SEM micrographs of the crystal"),
        ("EDS", "petroleum feedstocks exceed the budget", "elemental mapping by EDS"),
        ("OTHER", "another sample was measured fresh", "OTHER characterisation was reported"),
        ("STEM", "a systematic error was noted", "AC-STEM shows single atoms"),
    ]

    def test_uppercase_alias_does_not_match_inside_a_word(self):
        for alias, embedded, standalone in self.EMBEDDED:
            pattern = routing.compile_alias(alias)
            with self.subTest(alias=alias):
                self.assertIsNotNone(pattern)
                self.assertIsNone(pattern.search(embedded))
                self.assertIsNotNone(pattern.search(standalone))

    def test_pre_fix_condition_is_the_defect(self):
        """Positive control: an unguarded literal does match, so the assertion above is not vacuous."""
        for alias, embedded, _ in self.EMBEDDED:
            with self.subTest(alias=alias):
                self.assertIsNotNone(re.compile(re.escape(alias), re.IGNORECASE).search(embedded))

    def test_standalone_and_hyphen_adjacent_forms_still_match(self):
        for alias, text in [("TEM", "TEM images of the fresh catalyst"),
                            ("EPR", "EPR spectrum of Cu(II)"),
                            ("STEM", "aberration-corrected AC-STEM micrographs"),
                            ("XRD", "in-situ XRD patterns"),
                            ("EDS", "elemental mapping by EDS."),
                            ("NMR", "29Si CP/MAS NMR")]:
            with self.subTest(alias=alias):
                self.assertIsNotNone(routing.compile_alias(alias).search(text))

    def test_case_insensitive_lower_alias_stays_guarded(self):
        self.assertIsNone(routing.compile_alias("TEM").search("the system"))
        self.assertIsNotNone(routing.compile_alias("TEM").search("tem, and again TEM"))

    def test_chinese_alias_still_matches_in_running_text(self):
        pattern = routing.compile_alias("固体核磁")
        self.assertIsNotNone(pattern)
        self.assertIsNotNone(pattern.search("采用固体核磁表征确认骨架铝分布。"))

    def test_multi_word_alias_tolerates_wrapped_whitespace(self):
        pattern = routing.compile_alias("carbon balance")
        self.assertIsNotNone(pattern.search("the carbon\n balance was 98%"))
        self.assertIsNone(pattern.search("carbonbalance"))

    def test_alias_length_and_uncompilable_bounds(self):
        self.assertIsNone(routing.compile_alias("A"))
        self.assertIsNone(routing.compile_alias("x" * 101))
        self.assertIsNotNone(routing.compile_alias("H2-TPR"))


class PerformanceCandidateTriggerTests(unittest.TestCase):
    """B1: registry-absent English performance metrics must route for retrieval only.

    The 48 reaction_performance registry rows carry empty aliases and Chinese-only labels, so
    before this table a paper's "conversion"/"TOF" mention produced no performance route at all.
    Corpus forms are quoted from the three pilot IRs (see _p1_scratch/p5_s025_b1_contexts.json).
    """

    METRIC_SENTENCES = [
        ("conversion", "M56(30) demonstrated good catalytic stability, maintaining 100% cyclohexene conversion after 200 h on stream."),
        ("selectivity", "the selectivity for cyclohexylbenzene in the three samples is compared"),
        ("TOF", "The intrinsic activity was quantified by the turnover frequency (TOF) for THFA formation."),
        ("reaction_rate", "TOF data were measured at conversion <20% to ensure initial reaction rates and avoid mass transfer limitations."),
        ("activation_energy", "Apparent activation energy (Ea) was derived from the slope of the Arrhenius plot."),
        ("WHSV", "Reaction conditions: molar ratio 10, cyclohexene WHSV = 2 h-1, T = 160 C."),
        ("stability", "exceptional operational stability maintained over ten consecutive cycles"),
        ("recycle", "the catalyst exhibits stable performance over 10 consecutive cycles"),
        ("induction_period", "A pronounced induction period of approximately 60 min was observed for the passivated sample."),
        ("activity", "Pd/CeO2 exhibited limited activity (45.9% conversion) and was exclusively selective"),
    ]

    @classmethod
    def setUpClass(cls):
        cls.runtime = yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8"))
        cls.trigger_index = routing.build_trigger_profile_index(cls.runtime)
        cls.templates = {}
        cls.profile_ids = {row["profile_id"] for row in cls.runtime["extraction_profiles"]}

    def route(self, text, specs=None):
        return routing.match_candidate_technique_hits(text, self.trigger_index, self.templates, specs)

    def terms(self, text, specs=None):
        return {hit["candidate_term_id"] for hit in self.route(text, specs)}

    def test_corpus_metric_forms_route_to_the_performance_profile(self):
        for expected, text in self.METRIC_SENTENCES:
            with self.subTest(metric=expected):
                hits = [h for h in self.route(text) if h["registry_family"] == "reaction_performance"]
                self.assertIn(expected, {h["candidate_term_id"] for h in hits})
                for hit in hits:
                    self.assertEqual(hit["profile_id"], "reaction_performance_measurement_chain")
                    self.assertIn(hit["profile_id"], self.profile_ids)
                    self.assertEqual(hit["profile_selection"], "FAMILY_DEFAULT")

    def test_metric_candidates_never_assert_expert_knowledge(self):
        for _, text in self.METRIC_SENTENCES:
            for hit in self.route(text):
                if hit["registry_family"] != "reaction_performance":
                    continue
                self.assertIsNone(hit["vocabulary_ref"])
                self.assertIsNone(hit["matched_trigger_id"])
                self.assertFalse(hit["expert_trigger_declared"])
                self.assertTrue(hit["provisional"])
                self.assertEqual(hit["mapping_status"], "UNMAPPED_CANDIDATE")
                self.assertEqual(hit["match_method"], "CANDIDATE_METRIC_SURFACE_PATTERN")
                self.assertEqual(hit["route_status"], "ROUTED_CANDIDATE_METRIC")
                self.assertIsNone(hit["feature_template"])
                self.assertEqual(text[hit["source_start"]:hit["source_end"]], hit["surface_form"])

    def test_atomic_metrics_are_not_merged_into_one_route(self):
        text = "yield (%) = conversion x selectivity; TOF and reaction rates were also reported."
        terms = self.terms(text)
        self.assertTrue({"yield", "conversion", "selectivity", "TOF", "reaction_rate"} <= terms, terms)
        hits = self.route(text)
        keyed = {(h["registry_family"], h["candidate_term_id"]) for h in hits}
        self.assertEqual(len(keyed), len({h["candidate_term_id"] for h in hits}))

    def test_ambiguous_surface_forms_do_not_route(self):
        for text in [
            "D-HMQC methods were used for the 11B-29Si correlation, with a MAS rate of 14 kHz and a recycle delay of 0.3 s.",
            "the temperature was increased linearly at a rate of 10 C/min to 800 C",
            "Similar to the preparation of Ni/CeO2, yielding Ni-Pd/CeO2-IMP, Ni-Pd/TiO2-IMP.",
            "This process constitutes the essential dynamic self-healing cycle that regenerates the Ni site.",
            "the rate-limiting step for FA hydrogenation is the adsorption of H2",
            "Carbon-encapsulated Ni catalysts derived from cit- rate complexes for hydrogenation",
        ]:
            with self.subTest(text=text[:44]):
                metric_terms = {h["candidate_term_id"] for h in self.route(text)
                                if h["registry_family"] == "reaction_performance"}
                self.assertNotIn("recycle", metric_terms)
                self.assertNotIn("yield", metric_terms)
                self.assertNotIn("reaction_rate", metric_terms)
                self.assertNotIn("induction_period", metric_terms)

    def test_positive_controls_keep_the_ambiguous_guards_honest(self):
        self.assertIn("recycle", self.terms("the catalyst was reused after each cycle; cycle tests are in Figure S14."))
        self.assertIn("yield", self.terms("the THFA yield from FFA hydrogenation increased markedly."))
        self.assertIn("reaction_rate", self.terms("the reaction rate of the fresh catalyst was 12 mmol/g/h."))

    def test_specialist_metric_forms_win_over_generic_ones(self):
        terms = self.terms("fed at a weight hourly space velocity (WHSV) of 2 h-1, giving a space-time yield of 0.9 kg/L/h")
        self.assertIn("WHSV", terms)
        self.assertNotIn("space_velocity", terms)
        self.assertIn("space_time_yield", terms)

    def test_removing_the_performance_table_removes_the_routes(self):
        """Mutation control: the table is the mechanism, not a registry alias match."""
        for _, text in self.METRIC_SENTENCES:
            with self.subTest(text=text[:40]):
                self.assertEqual({h["candidate_term_id"] for h in self.route(text, specs=[])}, set())

    def test_technique_candidates_are_unaffected_by_the_performance_table(self):
        hits = self.route(SOLID_STATE_TEXT)
        self.assertEqual({h["registry_family"] for h in hits}, {"characterization_technique_candidate"})
        self.assertEqual(hits[0]["route_status"], "ROUTED_CANDIDATE_TECHNIQUE")

    def test_every_performance_spec_is_self_describing(self):
        for spec in routing.CANDIDATE_PERFORMANCE_TRIGGERS:
            with self.subTest(term=spec["candidate_term_id"]):
                self.assertEqual(spec["registry_family"], "reaction_performance")
                self.assertIn(spec["registry_family"], routing.PROFILE_BY_FAMILY)
                self.assertIsNone(spec["trigger_id"])
                self.assertEqual(spec["route_status"], "ROUTED_CANDIDATE_METRIC")
                self.assertTrue(spec["patterns"])
                for pattern in spec["patterns"]:
                    self.assertIsNotNone(re.compile(pattern))
        self.assertEqual(len(routing.CANDIDATE_PERFORMANCE_TRIGGERS),
                         len({s["candidate_term_id"] for s in routing.CANDIDATE_PERFORMANCE_TRIGGERS}))


REGISTRY_PATH = REPO / "docs" / "expert_feedback" / "normalized" / "domain_registry_candidate_v0_2.jsonl"
B2_MARKER = "P5-S02.5-B2"
PILOT_DIR = Path(__file__).resolve().parents[1]

# Each quote is a verbatim fragment of the cited element in output/document_ir, so the alias is
# tested under the same text damage (en-dashes, ligatures, table headers) the router sees.
ATTESTED = [
    {"term_id": "SS_NMR", "alias": "solid-state NMR", "element": "DOC009_p1_e0011",
     "quote": "Solid-state NMR experiments of 1H, 11B, and 29Si with single/double resonances"},
    {"term_id": "SS_NMR", "alias": "solid state NMR", "element": "DOC009_p5_e0005",
     "quote": "prohibiting the MWW nanosheets from further stacking to MCM-49, solid state NMR of 1D 11B and 11B–29Si"},
    {"term_id": "SS_NMR", "alias": "MAS NMR", "element": "DOC009_p3_e0001",
     "quote": "1D 1H MAS NMR, 11B MAS NMR and 11B–1H correlation experiments were carried out"},
    {"term_id": "XPS", "alias": "X-ray photoelectron spectroscopy", "element": "FU003_p4_e0001",
     "quote": "X-ray photoelectron spectroscopy (XPS) was employed to elucidate the surface electronic"},
    {"term_id": "TEM", "alias": "transmission electron microscopy", "element": "FU003_p3_e0003",
     "quote": "Transmission electron microscopy (TEM) examination con- ﬁrmed that both Ni/CeO2"},
    {"term_id": "TEM", "alias": "transmission electron microscope", "element": "DOC009_p3_e0000",
     "quote": "a high-resolution transmission electron microscope (HRTEM, JEOL JSM-2100)"},
    {"term_id": "HRTEM", "alias": "HR-TEM", "element": "FU003_p3_e0003",
     "quote": "High-resolution TEM (HR-TEM) images revealed the presence of Ni nanoparticles"},
    {"term_id": "SEM", "alias": "scanning electron microscope", "element": "DOC009_p2_e0006",
     "quote": "The crystal morphology and particle size were observed using a scanning electron microscope (SEM, Hitachi SU1510)"},
    {"term_id": "H2_TPR", "alias": "H2-TPR", "element": "FU003_p1_e0011",
     "quote": "includ- ing H2-TPR, H–D exchange, Pd loading optimization"},
    {"term_id": "H2_TPD", "alias": "H2-TPD", "element": "FU003_p3_e0005",
     "quote": "Figure 2a presents the H2-TPD proﬁles of in situ reduction are CeO2"},
    {"term_id": "NH3_TPD", "alias": "NH3-TPD", "element": "DOC009_p3_e0000",
     "quote": "desorption of ammonia (NH3-TPD) and the excess of 2,6-di-tert-butylpyridine"},
    {"term_id": "NH3_TPD", "alias": "temperature programmed desorption of ammonia", "element": "DOC009_p3_e0000",
     "quote": "the acidity properties of samples were tested by temperature programmed desorption of ammonia (NH3-TPD)"},
    {"term_id": "ICP_OES", "alias": "ICP-OES", "element": "DOC009_p2_e0006",
     "quote": "spectrometer (ICP-OES 7300DV, Per- kinElmer)"},
    {"term_id": "ICP_OES", "alias": "inductively coupled plasma-optical emission spectrometry", "element": "FU003_p2_e0008",
     "quote": "Inductively coupled plasma-optical emission spectrometry was con- ducted using PerkinElmer ICP-OES 7300DV"},
    {"term_id": "TGA", "alias": "thermogravimetric analysis", "element": "DOC009_p3_e0000",
     "quote": "The thermogravimetric analysis (TGA) was carried out with a Pyris Diamond TG/DTA analyzer"},
    {"term_id": "N2_PHYSISORPTION", "alias": "N2 adsorption-desorption", "element": "DOC009_p2_e0006",
     "quote": "The textural properties were determined by N2 adsorption–desorption on a Micromeritics ASAP-2020"},
    {"term_id": "N2_PHYSISORPTION", "alias": "BET", "element": "FU001-SI1_para_00013",
     "quote": "Table S6. Results of BET measurements."},
    {"term_id": "EDS", "alias": "energy-dispersive X-ray spectroscopy", "element": "FU003_p2_e0008",
     "quote": "Transmission electron microscopy (TEM) and energy-dispersive X-ray spectroscopy (EDS) were conducted"},
    {"term_id": "N2_PHYSISORPTION::bet_surface_area", "registry_id": "characterization_metric",
     "alias": "SBET", "element": "DOC009_p3_e0015",
     "quote": "B/Ale Si/B Si/(Al + B) SBET (m2 g−1) Sext (m2 g−1) Vtotal (cm3 g−1)"},
]

# Forms that occur in the corpus but must never become aliases: they would bind a generic or a
# differently-scoped surface form onto one expert term and assert knowledge the paper does not state.
FORBIDDEN_ALIASES = {
    ("characterization_technique", "SS_NMR"): {"NMR", "SS NMR", "CP/MAS NMR"},
    ("characterization_technique", "H2_TPR"): {"TPR"},
    ("characterization_technique", "H2_TPD"): {"TPD"},
    ("characterization_technique", "N2_PHYSISORPTION"): {"surface area"},
    ("characterization_technique", "XRD"): {"X-ray diffraction", "X-ray powder diffraction"},
    ("characterization_technique", "RAMAN"): {"Raman spectroscopy"},
}

EXPECTED_B2_ADDITIONS = {(item.get("registry_id", "characterization_technique"), item["term_id"], item["alias"])
                         for item in ATTESTED}


def registry_rows():
    import json
    return [json.loads(line) for line in REGISTRY_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def find_row(rows, term_id, registry_id="characterization_technique"):
    return next(row for row in rows if row["term_id"] == term_id and row["registry_id"] == registry_id)


class RegistryAliasEvidenceTests(unittest.TestCase):
    """B2 may only add literature-attested aliases; it may not merge expert terms."""

    @classmethod
    def setUpClass(cls):
        cls.rows = registry_rows()
        cls.added = {(row["registry_id"], row["term_id"], alias["value"])
                     for row in cls.rows for alias in row.get("aliases") or []
                     if alias.get("added_by") == B2_MARKER}

    def test_registry_row_count_is_unchanged_by_alias_additions(self):
        self.assertEqual(len(self.rows), 1291)

    def test_added_alias_set_is_exactly_the_attested_forms(self):
        self.assertEqual(EXPECTED_B2_ADDITIONS, self.added)

    def test_every_added_alias_carries_its_own_attestation(self):
        for row in self.rows:
            for alias in row.get("aliases") or []:
                if alias.get("added_by") != B2_MARKER:
                    continue
                with self.subTest(alias=alias["value"]):
                    self.assertEqual("literature_surface_form", alias.get("match_type"))
                    self.assertEqual("en", alias.get("language"))
                    evidence = alias.get("evidence") or []
                    self.assertTrue(evidence, "an added alias must cite a document/element")
                    self.assertTrue(all({"document_id", "element_id", "form"} <= set(item) for item in evidence))
                    self.assertTrue(all(item["form"].casefold().replace("\n", " ").split()
                                        == alias["value"].casefold().split() or
                                        item["form"].casefold() == alias["value"].casefold()
                                        for item in evidence),
                                    "the cited surface form must be the alias itself")

    def test_every_added_alias_refires_on_its_quoted_source(self):
        for item in ATTESTED:
            registry_id = item.get("registry_id", "characterization_technique")
            row = find_row(self.rows, item["term_id"], registry_id)
            added = {alias["value"] for alias in row["aliases"] if alias.get("added_by") == B2_MARKER}
            self.assertIn(item["alias"], added)
            pattern = routing.compile_alias(item["alias"])
            self.assertIsNotNone(pattern, item["alias"])
            match = pattern.search(routing.normalize(item["quote"]))
            with self.subTest(alias=item["alias"], element=item["element"]):
                self.assertIsNotNone(match, "alias must match the corpus sentence it was quoted from")
                self.assertEqual(item["alias"].casefold(),
                                 routing.normalize(match.group(0)).casefold())

    def test_added_alias_reaches_a_spelling_the_expert_aliases_could_not(self):
        for item in ATTESTED:
            registry_id = item.get("registry_id", "characterization_technique")
            row = find_row(self.rows, item["term_id"], registry_id)
            b2_values = {alias["value"] for alias in row["aliases"] if alias.get("added_by") == B2_MARKER}
            legacy = [form for form in routing.term_aliases(row) if form not in b2_values]
            alias_spans = [match.span() for match in
                           routing.compile_alias(item["alias"]).finditer(routing.normalize(item["quote"]))]
            self.assertTrue(alias_spans, item["alias"])
            with self.subTest(alias=item["alias"]):
                for form in legacy:
                    pattern = routing.compile_alias(form)
                    if not pattern:
                        continue
                    for match in pattern.finditer(routing.normalize(item["quote"])):
                        for start, end in alias_spans:
                            self.assertFalse(start < match.end() and match.start() < end,
                                             f"pre-B2 alias {form!r} already covered this span")

    def test_aliases_beyond_the_expert_labels_report_as_synonym_matches(self):
        for item in ATTESTED:
            registry_id = item.get("registry_id", "characterization_technique")
            row = find_row(self.rows, item["term_id"], registry_id)
            first_two = routing.term_aliases(row)[:2]
            with self.subTest(alias=item["alias"]):
                self.assertNotIn(item["alias"], first_two,
                                 "an appended alias must not masquerade as the expert's exact label")

    def test_ambiguous_surface_forms_are_not_bound_to_an_expert_term(self):
        for (registry_id, term_id), forbidden in FORBIDDEN_ALIASES.items():
            row = find_row(self.rows, term_id, registry_id)
            values = {alias.get("value") for alias in row.get("aliases") or []}
            with self.subTest(term=term_id):
                self.assertEqual(set(), values & forbidden)


class RegistryWinsSuppressionTests(unittest.TestCase):
    """A curated expert alias and a candidate surface pattern must not route the same span twice."""

    TEXT = ("Solid-state NMR experiments of 1H, 11B, and 29Si with single/double resonances "
            "and heteronuclear correlation were carried out on a Bruker Avance III.")

    @classmethod
    def setUpClass(cls):
        cls.rows = registry_rows()

    def route(self, tag: str, text: str | None = None, strip_b2: bool = False) -> dict:
        import json
        import shutil
        body = self.TEXT if text is None else text
        out = PILOT_DIR / tag
        shutil.rmtree(out, ignore_errors=True)
        (out / "document_ir").mkdir(parents=True)
        ir = {"document_id": "B2TEST", "elements": [{
            "element_id": "B2TEST_p1_e0001", "text": body,
            "source_anchor": {"document_id": "B2TEST", "element_id": "B2TEST_p1_e0001",
                              "element_type": "PARAGRAPH", "locator": "p1"}}]}
        (out / "document_ir" / "B2TEST_document_ir.json").write_text(
            json.dumps(ir, ensure_ascii=False), encoding="utf-8")
        with (out / "registry.jsonl").open("w", encoding="utf-8") as stream:
            for row in self.rows:
                if strip_b2:
                    row = dict(row, aliases=[a for a in row.get("aliases") or []
                                             if a.get("added_by") != B2_MARKER])
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        (out / "preprocessing_manifest.json").write_text(json.dumps({"documents": [{
            "document_id": "B2TEST", "parent_document_id": None, "path": "b2test.pdf",
            "status": "PASS", "document_ir": f"{tag}/document_ir/B2TEST_document_ir.json"}]}),
            encoding="utf-8")
        cfg = routing.load_config()
        cfg["output_dir"] = tag
        cfg["registry_terms"] = f"{tag}/registry.jsonl"
        try:
            return routing.build_route_plans(cfg)[0]
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_curated_alias_route_wins_and_the_candidate_span_is_recorded_as_suppressed(self):
        plan = self.route("output_b2_probe_curated")
        techniques = [route for route in plan["routes"]
                      if route["registry_family"].startswith("characterization_technique")]
        self.assertEqual(1, len(techniques), "the SS_NMR span must be routed exactly once")
        route = techniques[0]
        self.assertEqual("SS_NMR", route["vocabulary_ref"]["term_id"])
        self.assertEqual("SYNONYM_MATCH", route["mapping_status"])
        self.assertTrue(all(mention["match_method"] == "EXACT_OR_EXPERT_ALIAS"
                            for mention in route["mentions"]))
        self.assertEqual("solid-state NMR", route["mentions"][0]["matched_alias"])
        suppressions = plan["candidate_suppressions_by_registry"]
        self.assertTrue(suppressions, "the candidate route must be recorded, not silently dropped")
        self.assertTrue(all(row["suppression_reason"] == "CURATED_REGISTRY_ALIAS_COVERS_SPAN" for row in suppressions))
        self.assertTrue(all(any(x["term_id"] == "SS_NMR" for x in row["superseded_by"]) for row in suppressions))
        self.assertEqual(plan["candidate_suppressed_by_registry_count"], len(suppressions))

    def test_without_the_added_aliases_the_same_text_only_routes_as_a_candidate(self):
        plan = self.route("output_b2_probe_mutation", strip_b2=True)
        self.assertEqual([], plan["candidate_suppressions_by_registry"])
        techniques = [route for route in plan["routes"]
                      if route["registry_family"].startswith("characterization_technique")]
        self.assertTrue(techniques)
        self.assertTrue(all(route["vocabulary_ref"] is None for route in techniques),
                        "a candidate span must never be given an expert term_id")
        self.assertTrue(all(route["mapping_status"] == "UNMAPPED_CANDIDATE" for route in techniques))
        self.assertTrue(any(mention["match_method"] == "CANDIDATE_TECHNIQUE_SURFACE_PATTERN"
                            for route in techniques for mention in route["mentions"]))

    def test_suppression_is_identity_scoped_not_span_scoped(self):
        # "stability" is a curated property_category alias (PC09, characterization_measurement), so a
        # span-only rule would delete the B1 performance route and change which knowledge is sought.
        plan = self.route("output_b2_probe_identity",
                          text="The catalyst stability was measured for 100 h on stream.")
        curated = {route["vocabulary_ref"]["term_id"] for route in plan["routes"]
                   if route.get("vocabulary_ref")}
        self.assertIn("PC09", curated, "the positive control: the expert alias really does match this span")
        performance = [route for route in plan["routes"]
                       if route["profile_id"] == "reaction_performance_measurement_chain"]
        self.assertTrue(any(route["mapping_status"] == "UNMAPPED_CANDIDATE"
                            and mention["matched_alias"] == "stability"
                            for route in performance for mention in route["mentions"]),
                        "a colliding expert term must not steal another profile's candidate route")
        self.assertEqual([], [row for row in plan["candidate_suppressions_by_registry"]
                              if row["candidate_term_id"] == "stability"])


if __name__ == "__main__":
    unittest.main()
