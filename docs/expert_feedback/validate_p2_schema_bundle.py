"""Validate the P2 integrated candidate schema bundle and example relation refs."""

from pathlib import Path
import json

import yaml


ROOT = Path(__file__).resolve().parents[2]
MASTER_PATH = ROOT / "proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml"
EXAMPLES_PATH = ROOT / "docs/expert_feedback/P2_SCHEMA_EXAMPLES.yaml"


def load_yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def main() -> int:
    errors: list[str] = []
    master = load_yaml(MASTER_PATH)
    examples = load_yaml(EXAMPLES_PATH)
    example_schema_ref = (EXAMPLES_PATH.parent / examples.get("schema_ref", "")).resolve()
    if example_schema_ref != MASTER_PATH.resolve():
        errors.append(f"Examples do not point to current schema baseline: {example_schema_ref}")

    # Check every imported document exists and parses as YAML/JSONL where applicable.
    for key, value in master.get("imports", {}).items():
        if not isinstance(value, str) or not value.endswith((".yaml", ".jsonl")):
            continue
        path = (MASTER_PATH.parent / value).resolve()
        if not path.is_file():
            errors.append(f"Missing import {key}: {path}")
            continue
        if path.suffix == ".yaml":
            try:
                load_yaml(path)
            except Exception as exc:  # surfaced as a validation error, never hidden
                errors.append(f"Invalid YAML import {key}: {exc}")

    predicates = [item["id"] for item in master.get("canonical_predicates", [])]
    if len(predicates) != len(set(predicates)):
        errors.append("Canonical predicate IDs are not unique")
    predicate_set = set(predicates)
    predicate_set.update(master.get("predicate_mapping_policy", {}).get("aliases", {}).values())
    for section in ("registry_predicate_aliases", "document_predicate_aliases"):
        predicate_set.update(master.get("predicate_mapping_policy", {}).get(section, {}).values())
    for section in ("aliases", "registry_predicate_aliases", "document_predicate_aliases"):
        for alias, target in master.get("predicate_mapping_policy", {}).get(section, {}).items():
            if target not in predicates:
                errors.append(f"Predicate alias {alias} points to undefined predicate {target}")

    crosswalk_path = (MASTER_PATH.parent / master["imports"]["domain_predicate_crosswalk"]).resolve()
    try:
        crosswalk = load_yaml(crosswalk_path).get("crosswalk", {}).get("rows", [])
        if len(crosswalk) != 21:
            errors.append(f"Expected 21 expert relation mappings, found {len(crosswalk)}")
        source_contract_path = ROOT / "docs/expert_feedback/normalized/domain_registry_contract_v0_1.yaml"
        source_contract = load_yaml(source_contract_path)
        source_relations = {row["id"]: row for row in source_contract.get("relation_catalog", [])}
        mapped_ids = {row.get("source_id") for row in crosswalk}
        if mapped_ids != set(source_relations):
            errors.append("Crosswalk source relation IDs do not exactly cover the expert relation catalog")
        for row in crosswalk:
            target = row.get("canonical_predicate")
            if target is not None and target not in predicates:
                errors.append(f"Crosswalk {row.get('source_id')} points to undefined predicate {target}")
            if row.get("mapping_status") not in {
                "MAPPED", "MAPPED_WITH_REIFICATION", "MAPPED_SYMMETRIC",
                "MAPPED_SYMMETRIC_TYPED", "MAPPED_SOURCE_DIRECTION",
                "MAPPED_WITH_CONVENTION", "MAPPED_TAXONOMY",
                "MAPPED_WITH_DISTINCT_SCOPE", "MAPPED_WITH_CAUTION",
                "REGISTRY_GUIDANCE_ONLY", "REGISTRY_MAPPING_ONLY",
                "REGISTRY_GUIDANCE_EXTERNAL_TARGET", "UNRESOLVED_EXTERNAL_TARGET",
            }:
                errors.append(f"Crosswalk {row.get('source_id')} has an unknown mapping status")
            if row.get("directionality") not in {"DIRECTED", "SYMMETRIC"}:
                errors.append(f"Crosswalk {row.get('source_id')} lacks final directionality")
            source = source_relations.get(row.get("source_id"), {})
            if row.get("source_edge_attributes", []) != source.get("edge_attributes", []):
                errors.append(f"Crosswalk {row.get('source_id')} lost or changed source edge attributes")
            adjudication = row.get("gpt_semantic_adjudication", {})
            if adjudication.get("status") != "GPT_ADJUDICATED_FOR_DESIGN":
                errors.append(f"Crosswalk {row.get('source_id')} lacks final GPT design adjudication")
            if not row.get("semantic_definition"):
                errors.append(f"Crosswalk {row.get('source_id')} lacks a conservative semantic definition")
    except Exception as exc:
        errors.append(f"Could not validate expert relation crosswalk: {exc}")

    registry_manifest_path = (MASTER_PATH.parent / master["imports"]["domain_registry_manifest"]).resolve()
    registry_manifest = load_yaml(registry_manifest_path)
    expected_families = set(registry_manifest.get("registry_families", []))
    bound_families = {row.get("registry_family") for row in master.get("registry_instance_bindings", [])}
    if expected_families != bound_families:
        errors.append(
            "Registry family bindings incomplete: "
            f"missing={sorted(expected_families - bound_families)}, "
            f"extra={sorted(bound_families - expected_families)}"
        )

    terms_path = (MASTER_PATH.parent / master["imports"]["domain_registry_terms"]).resolve()
    registry_terms = [
        json.loads(line)
        for line in terms_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    expected_techniques = {
        term["term_id"] for term in registry_terms
        if term.get("registry_id") == "characterization_technique"
    }
    feature_groups = master.get("technique_feature_templates", {}).get("groups", [])
    covered_techniques = {
        technique_id
        for group in feature_groups
        for technique_id in group.get("technique_ids", [])
    }
    if expected_techniques - covered_techniques:
        errors.append(f"Characterization feature templates miss techniques: {sorted(expected_techniques - covered_techniques)}")
    if covered_techniques - expected_techniques:
        errors.append(f"Characterization feature templates contain unknown registry technique IDs: {sorted(covered_techniques - expected_techniques)}")
    if not master.get("record_types", {}).get("CharacterizationFeature"):
        errors.append("Generic CharacterizationFeature record type is missing")
    if not master.get("record_types", {}).get("SpectrumTrace"):
        errors.append("Generic SpectrumTrace record type is missing")
    trace_values = set(master.get("record_types", {}).get("SpectrumTrace", {}).get("fields", {}).get("trace_kind", {}).get("values", []))
    if "MICROSCOPY_IMAGE_OR_MAP" not in trace_values:
        errors.append("SpectrumTrace lacks microscopy image/map container kind")
    feature_profiles = master.get("characterization_feature_components", {}).get("ModalityFeatureProfiles", {})
    expected_profiles = {"mass_spectrometry", "diffraction", "temperature_programmed_and_thermal", "adsorption_and_porosimetry", "microscopy_and_elemental_mapping", "spectroscopy", "elemental_bulk_analysis"}
    if expected_profiles - set(feature_profiles):
        errors.append(f"Missing modality feature profiles: {sorted(expected_profiles - set(feature_profiles))}")

    expected_feature_kinds = {
        "PEAK", "BAND", "EDGE", "ION", "FRAGMENT", "ISOTOPE_PATTERN",
        "DIFFRACTION_REFLECTION", "THERMAL_EVENT", "ADSORPTION_POINT",
        "IMAGE_FEATURE", "ELEMENT_MAP", "CURVE_POINT", "OTHER",
    }
    feature_kinds = set(master.get("record_types", {}).get("CharacterizationFeature", {}).get("fields", {}).get("feature_kind", {}).get("values", []))
    if not expected_feature_kinds <= feature_kinds:
        errors.append(f"CharacterizationFeature misses feature kinds: {sorted(expected_feature_kinds - feature_kinds)}")
    if len(feature_groups) < 8:
        errors.append(f"Expected at least 8 characterization template groups, found {len(feature_groups)}")

    for example in examples.get("examples", []):
        local_ids = {record["record_id"] for record in example.get("records", [])}
        external_ids = {str(ref["ref"]) for ref in example.get("external_refs", [])}
        known_refs = local_ids | external_ids
        for relation in example.get("relations", []):
            if relation.get("predicate") not in predicate_set:
                errors.append(f"{example['id']}: unknown predicate {relation.get('predicate')}")
            for endpoint in ("subject", "object"):
                ref = str(relation.get(endpoint, ""))
                if ref not in known_refs:
                    errors.append(f"{example['id']}: unresolved relation {endpoint} ref {ref}")

    example_ids = {example.get("id") for example in examples.get("examples", [])}
    for required_example in ("mass_spectrum_ion_or_fragment", "xrd_diffraction_reflection"):
        if required_example not in example_ids:
            errors.append(f"Missing characterization example: {required_example}")

    print(f"Integrated schema: {MASTER_PATH.relative_to(ROOT)}")
    print(f"Imported YAML files checked: {sum(1 for v in master.get('imports', {}).values() if isinstance(v, str) and v.endswith('.yaml'))}")
    print(f"Canonical predicates: {len(predicates)}")
    print(f"Examples checked: {len(examples.get('examples', []))}")
    print(f"Validation errors: {len(errors)}")
    for error in errors:
        print(f"ERROR: {error}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
