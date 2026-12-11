"""Schema-driven prompt contract compilation for the isolated expert-feedback pilot.

This module deliberately stays under examples/: it is a P5 candidate implementation,
not a production pipeline change.
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path
from typing import Any

import yaml


def _read_yaml(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected YAML mapping at {path}")
    return value


def load_schema_and_runtime(schema_path: Path, runtime_path: Path) -> tuple[dict, dict, dict[str, dict]]:
    """Load candidate schema/runtime plus imported generic-node definitions."""
    schema = _read_yaml(schema_path)
    runtime = _read_yaml(runtime_path)
    record_types = deepcopy(schema.get("record_types", {}))
    generic_ref = schema.get("imports", {}).get("generic_nodes")
    if generic_ref:
        generic_path = (schema_path.parent / generic_ref).resolve()
        generic = _read_yaml(generic_path)
        for group in generic.values():
            if isinstance(group, dict):
                for node in group.get("nodes", []) or []:
                    if isinstance(node, dict) and node.get("id"):
                        record_types[node["id"]] = node
    schema["_compiled_record_types"] = record_types
    return schema, runtime, record_types


def relation_mapping_values(schema: dict) -> list[str]:
    return list(schema.get("relation_record", {}).get("fields", {}).get("mapping_status", {}).get("values", []))


def _field_names(definition: Any) -> list[str]:
    if isinstance(definition, dict):
        return list(definition)
    if isinstance(definition, list):
        return list(definition)
    return []


def _compact_fields(definition: Any) -> Any:
    """Keep machine-relevant types/enums/required constraints; omit prose descriptions."""
    if isinstance(definition, list):
        return list(definition)
    if not isinstance(definition, dict):
        return definition
    retained = {"type", "values", "nullable", "item", "items", "minimum_items", "maximum_items", "range", "length", "required", "fields", "pattern"}
    result = {}
    for name, spec in definition.items():
        if isinstance(spec, dict):
            result[name] = {key: _compact_fields(value) for key, value in spec.items() if key in retained}
        else:
            result[name] = spec
    return result


def profile_record_types(profile: str, runtime: dict, schema: dict) -> list[str]:
    profiles = {row.get("profile_id"): row for row in runtime.get("extraction_profiles", [])}
    row = profiles.get(profile)
    if not row:
        raise ValueError(f"Unknown extraction profile: {profile}")
    declared = schema.get("_compiled_record_types", schema.get("record_types", {}))
    requested = row.get("candidate_record_types", [])
    if not requested:
        raise ValueError(f"Profile {profile} has no candidate_record_types contract")
    missing = sorted(set(requested) - set(declared))
    if missing:
        raise ValueError(f"Profile {profile} references undeclared record types: {missing}")
    return list(dict.fromkeys(requested))


def _term_label(term: dict) -> str:
    label = term.get("canonical_label")
    if isinstance(label, dict):
        return label.get("en") or label.get("zh") or term.get("original_label", "")
    return str(label or term.get("original_label") or "")


def _scoped_expert_terms(tasks: list[dict], term_index: dict[tuple[str, str], dict]) -> list[dict]:
    """Return only matched terms, their direct parents, and profile-relevant children."""
    selected: dict[tuple[str, str], dict] = {}
    metrics_by_parent: dict[str, list[dict]] = defaultdict(list)
    for term in term_index.values():
        if term.get("registry_family") == "characterization_metric":
            for parent in term.get("parent_refs", []) or []:
                metrics_by_parent[parent].append(term)

    for task in tasks:
        ref = task.get("vocabulary_ref") or {}
        registry_id, term_id = ref.get("registry_id"), ref.get("term_id")
        hit = term_index.get((registry_id, term_id))
        if not hit:
            # Open-vocabulary routes retain their surface form and template, never a fabricated expert ID.
            selected[("open_vocabulary", str(task.get("route_task_id")))] = {
                "term_id": None,
                "surface_forms": task.get("surface_forms", []),
                "mapping_status": task.get("term_match_status"),
                "provisional": True,
            }
            continue
        key = (registry_id, term_id)
        selected[key] = {
            "registry_id": registry_id,
            "registry_version": ref.get("registry_version"),
            "term_id": term_id,
            "canonical_label": _term_label(hit),
            "term_kind": hit.get("term_kind"),
            "term_match_status": task.get("term_match_status"),
            "surface_forms": task.get("surface_forms", []),
            "parent_refs": hit.get("parent_refs", []),
            "relation_refs": hit.get("relation_refs", []),
            "attributes": hit.get("attributes", {}),
        }
        # A characterization hit loads only its own metric children, scoped by technique ID.
        if hit.get("registry_family") == "characterization_technique":
            parent_ref = f"characterization_technique:{term_id}"
            for metric in metrics_by_parent.get(parent_ref, []):
                selected[(metric["registry_id"], metric["term_id"])] = {
                    "registry_id": metric.get("registry_id"),
                    "registry_version": metric.get("registry_version"),
                    "term_id": metric.get("term_id"),
                    "canonical_label": _term_label(metric),
                    "term_kind": metric.get("term_kind"),
                    "parent_refs": metric.get("parent_refs", []),
                    "attributes": metric.get("attributes", {}),
                }
    return list(selected.values())


def compile_profile_contract(
    *, schema: dict, runtime: dict, profile: str, tasks: list[dict],
    relations: list[dict], term_index: dict[tuple[str, str], dict],
    crosswalk: list[dict],
) -> dict:
    """Compile the minimal, schema-derived contract required for one routed request."""
    all_types = schema.get("_compiled_record_types", schema.get("record_types", {}))
    selected_types = profile_record_types(profile, runtime, schema)
    profile_row = next(row for row in runtime["extraction_profiles"] if row["profile_id"] == profile)
    local_predicates = {row.get("canonical_predicate") for row in relations if row.get("canonical_predicate")}
    local_predicates.update(profile_row.get("canonical_relation_refs", []))
    source_relation_ids = set(profile_row.get("relation_catalog_refs", []))
    source_relation_ids.update(row.get("source_relation_id") for row in relations if row.get("source_relation_id"))
    mapped_candidates = [row for row in crosswalk if row.get("source_id") in source_relation_ids or row.get("canonical_predicate") in local_predicates]
    mapped_predicates = {row.get("canonical_predicate") for row in mapped_candidates if row.get("canonical_predicate")}
    selected_predicates = [
        row for row in schema.get("canonical_predicates", [])
        if row.get("id") in local_predicates | mapped_predicates and row.get("layer") == "document_instance"
    ]
    usable_predicates, blocked_predicates = [], []
    selected_set = set(selected_types)
    for row in selected_predicates:
        domain = set(str(row.get("domain", "")).split("|"))
        range_ = set(str(row.get("range", "")).split("|"))
        item = {key: row.get(key) for key in ("id", "domain", "range", "layer")}
        if domain & selected_set and range_ & selected_set:
            usable_predicates.append(item)
        else:
            blocked_predicates.append({**item, "reason": "domain_or_range_has_no_record_type_in_the_selected_profile"})
    usable_ids = {row["id"] for row in usable_predicates}
    mapped = [row for row in mapped_candidates if not row.get("canonical_predicate") or row.get("canonical_predicate") in usable_ids]
    enum = schema.get("enums", {})
    rel_fields = schema.get("relation_record", {}).get("fields", {})
    record_defs = {name: all_types[name] for name in selected_types}
    payload_contract = schema.get("pilot_payload_serialization_contract", {})
    return {
        "contract_version": "p5-s01-0.1",
        "schema_version": schema.get("schema_metadata", {}).get("version"),
        "profile_id": profile,
        "candidate_record_types": selected_types,
        "record_type_fields": {
            name: {"fields": _compact_fields(record_defs[name].get("fields", [])), "required": record_defs[name].get("required", [])}
            for name in selected_types
        },
        "record_type_required_fields": {name: record_defs[name].get("required", []) for name in selected_types if record_defs[name].get("required")},
        "record_common_fields": payload_contract.get("record_layout", {}).get("common_fields", []),
        "common_record_field_definitions": _compact_fields(schema.get("common_record", {}).get("fields", {})),
        "record_required_fields": payload_contract.get("record_layout", {}).get("required_record_fields", []),
        "relation_required_fields": payload_contract.get("relation_layout", {}).get("required_fields", []),
        "envelope_required_fields": payload_contract.get("envelope_required", []),
        "record_mapping_status_values": list(enum.get("MappingStatus", [])),
        "relation_mapping_status_values": list(rel_fields.get("mapping_status", {}).get("values", [])),
        "information_status_values": list(enum.get("InformationStatus", [])),
        "origin_values": list(enum.get("Origin", [])),
        "directionality_values": list(rel_fields.get("directionality", {}).get("values", [])),
        "relation_field_definitions": _compact_fields(rel_fields),
        "predicates": usable_predicates,
        "blocked_predicates": blocked_predicates,
        "expert_relation_mappings": [
            {**{key: row.get(key) for key in ("source_id", "source_domain", "source_range", "canonical_predicate", "directionality", "qualifier_handling", "guardrail") if row.get(key) is not None},
             **({"expert_relation_map_decision": row["mapping_status"]} if row.get("mapping_status") is not None else {})}
            for row in mapped
        ],
        "expert_knowledge_for_hits": _scoped_expert_terms(tasks, term_index),
        "profile_rules": profile_row.get("rules", []),
        "context_required": profile_row.get("context_required", []),
        "record_mapping_status_is_record_only": True,
        "relation_mapping_status_is_relation_only": True,
        "internal_term_match_status_field": "term_match_status",
        "registry_relations_are_retrieval_guidance_not_document_facts": True,
    }


def compile_system_prompt(schema: dict, profile_contract: dict) -> str:
    """Render concise instructions from the same contract consumed by validation."""
    version = schema.get("schema_metadata", {}).get("version") or profile_contract.get("schema_version", "unknown")
    record_shape = {name: "<value>" for name in profile_contract.get("record_common_fields", [])}
    record_shape["provenance"] = {"schema_version": version}
    record_shape["fields"] = {"<schema_field_path>": "<value>"}
    record_shape["source_anchors"] = [{"document_id": "<document_id>", "element_id": "<supplied_element_id>", "element_type": "<Schema_element_type>"}]
    relation_shape = {name: "<value>" for name in profile_contract.get("relation_field_definitions", {})}
    for required in profile_contract.get("relation_required_fields", []):
        relation_shape.setdefault(required, "<value>")
    relation_shape["source_anchors"] = [{"document_id": "<document_id>", "element_id": "<supplied_element_id>", "element_type": "<Schema_element_type>"}]
    output_shape = {
        "document_id": "<document_id>", "profile_id": profile_contract.get("profile_id"),
        "records": [record_shape], "relations": [relation_shape], "unresolved": [], "warnings": [],
    }
    return "\n".join([
        f"Extract source-grounded scientific information under Schema {version}; return a candidate JSON object, not Markdown.",
        "Write canonical labels and descriptions in English; preserve source surface forms and quotations verbatim.",
        "Registry hits and relations are retrieval guidance, never paper facts. Unknown terms keep their raw name and use a provisional mapping only when source evidence supports an instance.",
        "Keep record mapping_status separate from relation mapping_status. term_match_status is an internal routing hint and must never be copied to either output status.",
        "Use only the listed record types, fields, enum values and document-instance predicates. Each relation must have endpoints and predicate-compatible domain/range.",
        "Preserve observations, evidence, author claims, hypotheses, limitations, alternative explanations, conflicts, and system inferences as distinct information.",
        "Do not invent measurements, conditions, assignments, endpoints, pages, element IDs or evidence strength. Every record and relation needs a supplied source anchor.",
        "The input payload includes the machine-readable profile_contract compiled from the Schema: allowed record types/field definitions, required fields, enum values, relation mapping enums, and predicate domain/range. Follow it exactly.",
        "Return this JSON shape; use only schema-defined field paths and values: " + json.dumps(output_shape, ensure_ascii=False, separators=(",", ":")),
    ])

