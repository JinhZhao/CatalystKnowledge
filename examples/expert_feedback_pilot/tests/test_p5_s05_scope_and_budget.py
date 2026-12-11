"""Deterministic tests for the S02.5 rescue-run plumbing (scope filter + context budget).

The rescue run must be able to plan a subset of document/profile pairs without silently losing a
requested pair, and it must be able to lower the per-call context budget without rewriting
pilot_config.yaml. Both properties are checked offline: no LLM call, no credential, no Schema change.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))


def units(count, size):
    return [{"element_id": f"D_p1_e{i:04d}", "page": 1, "text": "x" * size} for i in range(count)]


def payload(unit_list):
    return {"context_units": unit_list, "route_tasks": [], "relation_candidates": []}


class S05ScopeFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pilot_llm_workflow as workflow
        cls.filter = staticmethod(workflow.filter_profiles_to_scope)

    def test_no_scope_keeps_every_profile_unchanged(self):
        contexts = {"characterization_measurement": payload(units(2, 10)), "solid_state_nmr_peak_and_assignment": payload(units(2, 10))}
        kept, seen = self.filter(contexts, "DOC009", None)
        self.assertEqual(kept, contexts)
        self.assertEqual(seen, set())

    def test_only_requested_pair_of_this_document_survives(self):
        contexts = {"characterization_measurement": payload(units(2, 10)),
                    "catalyst_composition_and_preparation": payload(units(2, 10)),
                    "solid_state_nmr_peak_and_assignment": payload(units(2, 10))}
        kept, seen = self.filter(contexts, "DOC009", {("DOC009", "characterization_measurement")})
        self.assertEqual(list(kept), ["characterization_measurement"])
        self.assertEqual(seen, {("DOC009", "characterization_measurement")})

    def test_scope_is_pair_granular_not_profile_granular(self):
        # The same profile name exists in FU003; scoping DOC009 must not let FU003 through, and vice versa.
        contexts = {"characterization_measurement": payload(units(2, 10))}
        kept, seen = self.filter(contexts, "FU003", {("DOC009", "characterization_measurement")})
        self.assertEqual(kept, {})
        self.assertEqual(seen, set())

    def test_requested_pair_without_contexts_is_not_marked_seen(self):
        # The manifest must report this as pairs_without_contexts instead of pretending it ran.
        contexts = {"characterization_measurement": payload(units(2, 10))}
        kept, seen = self.filter(contexts, "DOC009", {("DOC009", "catalyst_performance_reaction_condition")})
        self.assertEqual(kept, {})
        self.assertEqual(seen, set())

    def test_empty_scope_drops_everything_visibly(self):
        contexts = {"characterization_measurement": payload(units(2, 10))}
        kept, seen = self.filter(contexts, "DOC009", set())
        self.assertEqual(kept, {})
        self.assertEqual(seen, set())

    def test_multiple_pairs_of_one_document_are_kept_together(self):
        contexts = {"characterization_measurement": payload(units(2, 10)),
                    "catalyst_composition_and_preparation": payload(units(2, 10)),
                    "solid_state_nmr_peak_and_assignment": payload(units(2, 10))}
        scope = {("DOC009", "characterization_measurement"), ("DOC009", "catalyst_composition_and_preparation")}
        kept, seen = self.filter(contexts, "DOC009", scope)
        self.assertEqual(sorted(kept), ["catalyst_composition_and_preparation", "characterization_measurement"])
        self.assertEqual(seen, scope)

    def test_helper_is_pure(self):
        contexts = {"characterization_measurement": payload(units(2, 10)), "other": payload(units(1, 10))}
        before = json.dumps(sorted(contexts))
        self.filter(contexts, "DOC009", {("DOC009", "characterization_measurement")})
        self.assertEqual(json.dumps(sorted(contexts)), before)


class S05ContextBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pilot_llm_workflow as workflow
        cls.make_chunks = staticmethod(workflow.make_chunks)

    def test_smaller_budget_produces_more_chunks_and_stays_under_limit(self):
        big = self.make_chunks(payload(units(20, 900)), 14000)
        small = self.make_chunks(payload(units(20, 900)), 9000)
        self.assertGreater(len(small), len(big))
        for chunk in small:
            self.assertLessEqual(sum(len(json.dumps(u, ensure_ascii=False)) for u in chunk), 9000)

    def test_chunk_unit_count_is_conserved_across_budgets(self):
        source = units(20, 900)
        for budget in (14000, 9000, 7000):
            chunks = self.make_chunks(payload(source), budget)
            self.assertEqual(sum(len(c) for c in chunks), len(source), f"budget {budget} lost units")
            self.assertEqual([u["element_id"] for c in chunks for u in c], [u["element_id"] for u in source])

    def test_run_extraction_exposes_the_rescue_parameters(self):
        import inspect
        import pilot_llm_workflow as workflow
        params = inspect.signature(workflow.run_extraction).parameters
        for name in ("scope_filter", "resume_run_id", "max_chunks", "document_filter"):
            self.assertIn(name, params)
        self.assertIsNone(params["scope_filter"].default, "the default must mean 'no scoping', not 'run nothing'")


if __name__ == "__main__":
    unittest.main()
