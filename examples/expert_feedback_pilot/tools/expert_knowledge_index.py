"""Expert knowledge relation index and bounded neighborhood loading (P5-S02.2).

The registry stores hierarchy and relation references but nothing traversed them
(GAP-01). Everything here is driven by the expert-declared runtime policy: the hop
bound comes from `lazy_loading.same_class_expansion`, child loading is conditional on
the hit profile declaring the edge the child itself carries, and a relation without a
crosswalk row is reported as skipped instead of being given a canonical predicate.
"""

from __future__ import annotations

import re

REF_PATTERN = re.compile(r"^\s*([^:\s]+)\s*:\s*([^\s]+)\s*$")
DOCUMENT_FACT_LAYERS = {"document_instance"}
UNRESOLVED_STATUSES = {"UNRESOLVED_EXTERNAL_TARGET", "REGISTRY_GUIDANCE_EXTERNAL_TARGET"}


def term_key(registry_id: str, term_id: str) -> str:
    return f"{registry_id}:{term_id}"


def parse_ref(ref: str) -> str | None:
    match = REF_PATTERN.match(str(ref or ""))
    return term_key(match.group(1), match.group(2)) if match else None


def build_expert_relation_index(terms: list[dict]) -> dict:
    nodes: dict[str, dict] = {}
    parents: dict[str, list[str]] = {}
    children: dict[str, list[str]] = {}
    malformed: list[str] = []
    dangling: list[str] = []

    for row in terms:
        key = term_key(row.get("registry_id", ""), row.get("term_id", ""))
        nodes.setdefault(key, row)

    for key, row in nodes.items():
        for ref in row.get("parent_refs") or []:
            parsed = parse_ref(ref)
            if not parsed:
                malformed.append(f"{key}<-{ref}")
                continue
            if parsed not in nodes:
                dangling.append(f"{key}->{parsed}")
                continue
            parents.setdefault(key, []).append(parsed)
            children.setdefault(parsed, []).append(key)

    relation_names = {key: list(row.get("relation_refs") or []) for key, row in nodes.items() if row.get("relation_refs")}
    return {
        "nodes": nodes,
        "parents": {k: sorted(set(v)) for k, v in parents.items()},
        "children": {k: sorted(set(v)) for k, v in children.items()},
        "relation_names": relation_names,
        "malformed_parent_refs": sorted(set(malformed)),
        "dangling_parent_refs": sorted(set(dangling)),
        "stats": {
            "terms": len(nodes),
            "hierarchy_edges": sum(len(v) for v in parents.values()),
            "terms_with_parent": len(parents),
            "terms_with_children": len(children),
            "terms_with_relation_refs": len(relation_names),
        },
    }


def build_profile_relation_catalog(profiles: list[dict], crosswalk_rows: list[dict]) -> dict:
    """Turn each profile's expert relation_catalog_refs into typed relation tasks."""
    by_source: dict[str, dict] = {}
    for row in crosswalk_rows:
        source_id = row.get("source_id")
        if source_id:
            by_source.setdefault(source_id, row)

    catalog: dict[str, list[dict]] = {}
    skipped: dict[str, list[dict]] = {}
    for profile in profiles:
        profile_id = profile.get("profile_id")
        if not profile_id:
            continue
        tasks, drops = [], []
        for source_id in profile.get("relation_catalog_refs") or []:
            row = by_source.get(source_id)
            if not row:
                drops.append({"source_relation_id": source_id, "skip_reason": "NO_CROSSWALK_ROW"})
                continue
            if row.get("mapping_status") in UNRESOLVED_STATUSES:
                drops.append({"source_relation_id": source_id, "skip_reason": "UNRESOLVED_RELATION_TARGET",
                              "mapping_status": row.get("mapping_status")})
                continue
            if set(row.get("record_layer") or "") and row.get("record_layer") not in DOCUMENT_FACT_LAYERS:
                drops.append({"source_relation_id": source_id, "skip_reason": "REGISTRY_ONLY_NOT_DOCUMENT_FACT",
                              "record_layer": row.get("record_layer")})
                continue
            predicate = row.get("canonical_predicate")
            if not predicate:
                drops.append({"source_relation_id": source_id, "skip_reason": "NO_CANONICAL_PREDICATE"})
                continue
            tasks.append({
                "source_relation_id": source_id,
                "canonical_predicate": predicate,
                "subject_type": row.get("source_domain"),
                "object_type": row.get("source_range"),
                "directionality": row.get("directionality"),
                "mapping_status": row.get("mapping_status"),
                "guardrail": row.get("guardrail"),
                "qualifier_handling": row.get("qualifier_handling"),
            })
        catalog[profile_id] = tasks
        skipped[profile_id] = drops
    return {"relation_tasks": catalog, "skipped": skipped, "crosswalk_source_ids": sorted(by_source)}


def hop_policy(runtime: dict) -> dict:
    lazy = runtime.get("lazy_loading") or {}
    same_class = lazy.get("same_class_expansion") or {}
    return {
        "default_hops": int(same_class.get("default_hops", 0)),
        "maximum_hops": int(same_class.get("maximum_hops", same_class.get("default_hops", 0))),
        "on_hit_load": list((lazy.get("on_exact_or_alias_hit") or {}).get("load") or []),
        "efficiency_guard": dict(lazy.get("efficiency_guard") or {}),
    }


def expand_term_neighborhood(index: dict, key: str, *, profile: dict | None = None,
                            hops: int = 1, max_nodes: int | None = None) -> dict:
    """Bounded BFS over the expert hierarchy. Directions are only followed while the
    profile declares the relation the neighbour carries, so an unrequested profile
    expansion never silently grows the prompt."""
    policy_profile = profile or {}
    declared_relations = set(policy_profile.get("relation_catalog_refs") or [])
    visited = {key}
    frontier = [key]
    loaded: list[dict] = []
    edges: list[dict] = []
    truncated_by_budget = False
    executed_hops = 0

    for hop in range(1, max(hops, 0) + 1):
        next_frontier: list[str] = []
        for current in frontier:
            neighbours = [(parent, "parent") for parent in index["parents"].get(current, [])]
            for child in index["children"].get(current, []):
                child_relations = set(index["relation_names"].get(child, []))
                # A child is loaded only when the profile asks for the edge that child declares.
                if declared_relations and (child_relations & declared_relations):
                    neighbours.append((child, "child"))
            for neighbour, direction in neighbours:
                if neighbour in visited:
                    continue
                if max_nodes is not None and len(loaded) >= max_nodes:
                    truncated_by_budget = True
                    break
                visited.add(neighbour)
                next_frontier.append(neighbour)
                loaded.append({
                    "term_key": neighbour,
                    "registry_id": neighbour.split(":", 1)[0],
                    "term_id": neighbour.split(":", 1)[1],
                    "relation_from_hit": index["relation_names"].get(neighbour, []),
                    "direction": direction,
                    "hop": hop,
                })
                edges.append({"from": current, "to": neighbour, "direction": direction,
                              "predicate": _structure_predicate(direction, index["relation_names"].get(neighbour, [])),
                              "hop": hop})
            if truncated_by_budget:
                break
        executed_hops = hop
        frontier = next_frontier
        if truncated_by_budget or not frontier:
            break

    node_rows = [dict(index["nodes"][item], term_key=item) for item in sorted(visited)]
    return {
        "root_term_key": key,
        "root_in_registry": key in index["nodes"],
        "requested_hops": hops,
        "executed_hops": executed_hops,
        "neighbors": loaded,
        "edges": edges,
        "loaded_term_ids": sorted(visited),
        "neighbor_count": len(loaded),
        "truncated_by_node_budget": truncated_by_budget,
        "neighborhood_chars": sum(len(str(row.get("canonical_label", ""))) for row in node_rows),
    }


def _structure_predicate(direction: str, relation_names: list[str]) -> str:
    if "has_metric" in relation_names:
        return "HAS_METRIC"
    if "measured_as" in relation_names:
        return "MEASURED_AS"
    if "belongs_to_category" in relation_names:
        return "BELONGS_TO_CATEGORY"
    if direction == "parent":
        return "SUBCLASS_OF"
    return "SUBCLASS_OF_INVERSE"


def knowledge_for_hit(index: dict, policy: dict, vocabulary_ref: dict | None,
                      profile: dict | None = None) -> dict | None:
    """Load the runtime-described neighborhood for one registry hit. Candidate hits
    without a vocabulary_ref get no expert knowledge instead of a fuzzy match."""
    if not vocabulary_ref:
        return None
    key = term_key(vocabulary_ref.get("registry_id", ""), vocabulary_ref.get("term_id", ""))
    if key not in index["nodes"]:
        return {"root_term_key": key, "root_in_registry": False, "neighbors": [], "edges": [],
                "loaded_term_ids": [], "neighbor_count": 0, "skip_reason": "HIT_TERM_NOT_IN_REGISTRY"}
    maximum = int(policy.get("maximum_hops", 0))
    expansion = expand_term_neighborhood(index, key, profile=profile, hops=maximum)
    expansion["hop_budget_source"] = "runtime_lazy_loading_same_class_expansion"
    expansion["runtime_default_hops"] = int(policy.get("default_hops", 0))
    expansion["runtime_maximum_hops"] = maximum
    expansion["knowledge_layer"] = "EXPERT_REGISTRY_HIERARCHY"
    expansion["is_document_fact"] = False
    return expansion
