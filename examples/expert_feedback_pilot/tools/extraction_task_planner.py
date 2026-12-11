"""Extraction task planner driven by the expert relation catalog (P5-S02.3, GAP-02).

The route stage produced relation hints from a fixed cue regex map, which is not the
expert relation catalog. This planner turns each routed profile's declared catalog refs into
typed relation tasks, then grounds both endpoints in the record types that the document's own
registry hits resolve to through `schema.registry_instance_bindings`. Endpoint types are taken
from `schema.canonical_predicates` (domain/range/layer), so a registry-only predicate or an
unresolved crosswalk target is reported as skipped instead of becoming a task. Tasks are plans:
they never assert that a relation exists in the paper.
"""

from __future__ import annotations

from collections import Counter

DOCUMENT_INSTANCE_LAYER = "document_instance"
PLANNER_VERSION = "p5_s02_catalog_and_knowledge_driven_task_planner_v2"
GROUNDED_BOTH = "GROUNDED_BOTH_ENDPOINTS_CANDIDATE"
NEEDS_SECOND = "NEEDS_SECOND_DISTINCT_ENDPOINT"
GROUNDED_ONE = "ONE_ENDPOINT_CANDIDATE_GROUNDED"
NOT_GROUNDED = "NOT_GROUNDED_IN_DOCUMENT"
PROMPT_ELIGIBLE_STATUSES = {GROUNDED_BOTH, NEEDS_SECOND, GROUNDED_ONE}


def split_types(value) -> set[str]:
    return {part.strip() for part in str(value or "").split("|") if part.strip()}


def build_record_type_index(schema: dict) -> dict[str, dict]:
    """Expert-declared mapping from registry family to the record instance it may ground."""
    index: dict[str, dict] = {}
    for row in schema.get("registry_instance_bindings") or []:
        family = row.get("registry_family")
        if not family:
            continue
        index[family] = {
            "instance_record_types": sorted(split_types(row.get("instance_record_type"))),
            "binding_field": row.get("binding_field"),
            "note": row.get("note"),
        }
    return index


def build_predicate_contract(schema: dict) -> dict[str, dict]:
    contract: dict[str, dict] = {}
    for row in schema.get("canonical_predicates") or []:
        predicate = row.get("id")
        if not predicate:
            continue
        contract[predicate] = {
            "domain": split_types(row.get("domain")),
            "range": split_types(row.get("range")),
            "layer": row.get("layer"),
            "row": row,
        }
    return contract


def endpoint_candidates(routes: list[dict], bindings: dict[str, dict]) -> tuple[dict[str, list[dict]], dict[str, int]]:
    """Resolve routed hits to endpoint candidates per record type.

    Families without a schema binding yield no candidates instead of being guessed into a
    record type, and are counted so the gap stays visible.
    """
    by_type: dict[str, list[dict]] = {}
    unbound: dict[str, int] = {}
    for route in routes:
        family = route.get("registry_family")
        entry = bindings.get(family or "")
        if not entry or not entry["instance_record_types"]:
            unbound[str(family)] = unbound.get(str(family), 0) + 1
            continue
        vocabulary = route.get("vocabulary_ref") or {}
        for record_type in entry["instance_record_types"]:
            by_type.setdefault(record_type, []).append({
                "route_task_id": route.get("route_task_id"),
                "registry_family": family,
                "registry_id": vocabulary.get("registry_id"),
                "term_id": vocabulary.get("term_id") or route.get("registry_family"),
                "profile_id": route.get("profile_id"),
                "mapping_status": route.get("mapping_status"),
                "mention_count": route.get("mention_count", 0),
                "source_anchors": [dict(anchor) for anchor in (route.get("source_anchors") or [])[:3]],
            })
    return by_type, dict(sorted(unbound.items()))


def _select(candidates: dict[str, list[dict]], types: set[str]) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple] = set()
    for record_type in sorted(types & set(candidates)):
        for candidate in candidates[record_type]:
            key = (candidate.get("route_task_id"), record_type)
            if key in seen:
                continue
            seen.add(key)
            rows.append({**candidate, "matched_record_type": record_type})
    return rows


KNOWLEDGE_DRIVEN_TASK_KIND = "KNOWLEDGE_DRIVEN_RULE"
RUNTIME_RULES_KEY = "knowledge_driven_task_planning"


def build_knowledge_driven_rules(runtime: dict) -> dict:
    """Read the expert-declared knowledge-driven planning rules from the runtime manifest.

    A missing section yields an empty plan set instead of falling back to invented rules, so the
    planner behaviour stays traceable to what the expert actually declared.
    """
    section = (runtime or {}).get(RUNTIME_RULES_KEY) or {}
    profiles = {}
    for profile_id, row in (section.get("profiles") or {}).items():
        rules = []
        for rule in row.get("rules") or []:
            if not rule.get("rule_id") or not rule.get("predicate"):
                continue
            rules.append({
                "rule_id": rule["rule_id"],
                "intent": rule.get("intent"),
                "predicate": rule["predicate"],
                "subject_families": list(rule.get("subject_families") or []),
                "object_families": list(rule.get("object_families") or []),
                "anchor_families": list(rule.get("anchor_families") or []),
                "anchor_term_ids": list(rule.get("anchor_term_ids") or []),
                "expert_relation_guidance": list(rule.get("expert_relation_guidance") or []),
                "guidance_layer": rule.get("guidance_layer"),
                "endpoint_gap_note": rule.get("endpoint_gap_note"),
                "semantics": rule.get("semantics"),
            })
        profiles[profile_id] = rules
    return {
        "profiles": profiles,
        "metadata": {key: value for key, value in section.items() if key != "profiles"},
        "declared": bool(section),
    }


def _task_row(base: dict, *, status: str, subject: list[dict], object_: list[dict],
              notes: list[str], sequence: int, document_id: str,
              warning: str = "Planned extraction task derived from the expert catalog and registry hits; not an extracted paper relation.") -> dict:
    return {
        "task_id": f"{document_id}-ET{sequence:04d}",
        **base,
        "task_status": status,
        "prompt_eligible": status in PROMPT_ELIGIBLE_STATUSES,
        "subject_candidates": subject,
        "object_candidates": object_,
        "subject_candidate_count": len(subject),
        "object_candidate_count": len(object_),
        "notes": notes,
        "is_document_fact": False,
        "warning": warning,
    }


def route_anchor_refs(route: dict) -> set[str]:
    """Expert term references a route may answer to, including its owning technique.

    A technique-scoped characterization metric carries the identity
    `characterization_metric:<registry_version>:<technique_id>::<metric_id>`, so its route also
    answers to the technique anchor rather than only to its own compound id.
    """
    vocabulary = route.get("vocabulary_ref") or {}
    registry_id = vocabulary.get("registry_id") or ""
    term_id = vocabulary.get("term_id") or ""
    refs = {f"{registry_id}:{term_id}"} if registry_id or term_id else set()
    if registry_id == "characterization_metric" and "::" in term_id:
        refs.add(f"characterization_technique:{term_id.split('::', 1)[0]}")
    return refs


def _family_candidates(routes: list[dict], bindings: dict[str, dict], families: list[str],
                       allowed_types: set[str], *, rule_id: str, side: str,
                       anchor_term_ids: list[str] | None = None,
                       anchor_families: list[str] | None = None) -> tuple[list[dict], list[dict], list[str], int]:
    """Ground one rule endpoint from the families the expert declared for that side.

    A declared family with no route in this document is reported as absent instead of skipped:
    the rule still stands as expert knowledge, the document simply did not mention it.
    """
    wanted = list(dict.fromkeys(families or []))
    anchors = set(anchor_term_ids or [])
    scoped_families = set(anchor_families or [])
    rows: list[dict] = []
    skips: list[dict] = []
    seen: set[tuple] = set()
    matched: set[str] = set()
    scope_filtered = 0
    for route in routes:
        family = route.get("registry_family")
        if family not in wanted:
            continue
        if anchors and family in scoped_families and not (route_anchor_refs(route) & anchors):
            scope_filtered += 1
            continue
        matched.add(family)
        entry = bindings.get(family or "")
        if not entry or not entry["instance_record_types"]:
            skips.append({"rule_id": rule_id, "side": side, "registry_family": family,
                          "skip_reason": "RULE_FAMILY_WITHOUT_SCHEMA_BINDING"})
            continue
        bound = sorted(set(entry["instance_record_types"]) & allowed_types)
        if not bound:
            skips.append({"rule_id": rule_id, "side": side, "registry_family": family,
                          "bound_record_types": entry["instance_record_types"],
                          "allowed_record_types": sorted(allowed_types),
                          "skip_reason": "RULE_FAMILY_TYPES_OUTSIDE_PREDICATE_ENDPOINT"})
            continue
        vocabulary = route.get("vocabulary_ref") or {}
        for record_type in bound:
            key = (route.get("route_task_id"), record_type)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "route_task_id": route.get("route_task_id"),
                "registry_family": family,
                "registry_id": vocabulary.get("registry_id"),
                "term_id": vocabulary.get("term_id") or family,
                "profile_id": route.get("profile_id"),
                "mapping_status": route.get("mapping_status"),
                "mention_count": route.get("mention_count", 0),
                "source_anchors": [dict(anchor) for anchor in (route.get("source_anchors") or [])[:3]],
                "matched_record_type": record_type,
                "declared_rule_id": rule_id,
                "declared_rule_side": side,
            })
    absent = [family for family in wanted if family not in matched]
    return rows, skips, absent, scope_filtered


def plan_knowledge_driven_tasks(*, document_id: str, contract: dict[str, dict], bindings: dict[str, dict],
                                routes: list[dict], rules_by_profile: dict[str, list[dict]] | None,
                                planned_keys: dict[tuple, str], start_sequence: int) -> tuple[list[dict], list[dict], list[dict]]:
    """Turn each expert-declared planning rule into a typed retrieval task.

    Rules never widen the Schema: a rule whose predicate is absent from the contract or whose
    layer is not document_instance is reported as skipped, and an endpoint type no registry
    family can instance-bind is reported as a gap instead of being invented.
    """
    bindable_types: set[str] = set()
    for entry in bindings.values():
        bindable_types.update(entry["instance_record_types"])

    tasks: list[dict] = []
    skips: list[dict] = []
    endpoint_gaps: list[dict] = []
    sequence = start_sequence
    for profile_id, rules in sorted((rules_by_profile or {}).items()):
        for rule in rules:
            predicate = rule["predicate"]
            rule_id = rule["rule_id"]
            row = contract.get(predicate)
            if not row:
                skips.append({"scope": profile_id, "rule_id": rule_id, "canonical_predicate": predicate,
                              "skip_reason": "RULE_PREDICATE_NOT_IN_SCHEMA_CONTRACT"})
                continue
            if row["layer"] != DOCUMENT_INSTANCE_LAYER:
                skips.append({"scope": profile_id, "rule_id": rule_id, "canonical_predicate": predicate,
                              "predicate_layer": row["layer"],
                              "skip_reason": "RULE_PREDICATE_NOT_DOCUMENT_INSTANCE_LAYER"})
                continue
            if not rule["subject_families"] and not rule["object_families"]:
                skips.append({"scope": profile_id, "rule_id": rule_id, "canonical_predicate": predicate,
                              "skip_reason": "RULE_WITHOUT_DECLARED_ENDPOINT_FAMILIES"})
                continue
            subject, subject_skips, subject_absent, subject_filtered = _family_candidates(
                routes, bindings, rule["subject_families"], row["domain"], rule_id=rule_id, side="subject",
                anchor_term_ids=rule.get("anchor_term_ids"), anchor_families=rule.get("anchor_families"))
            object_, object_skips, object_absent, object_filtered = _family_candidates(
                routes, bindings, rule["object_families"], row["range"], rule_id=rule_id, side="object",
                anchor_term_ids=rule.get("anchor_term_ids"), anchor_families=rule.get("anchor_families"))
            skips.extend(subject_skips)
            skips.extend(object_skips)

            base = {
                "profile_id": profile_id,
                "task_kind": KNOWLEDGE_DRIVEN_TASK_KIND,
                "rule_id": rule_id,
                "planner_intent": rule.get("intent"),
                "canonical_predicate": predicate,
                "predicate_layer": row["layer"],
                "schema_domain": sorted(row["domain"]),
                "schema_range": sorted(row["range"]),
                "anchor_registry_families": rule.get("anchor_families") or [],
                "anchor_term_ids": rule.get("anchor_term_ids") or [],
                "scope_filtered_subject_route_count": subject_filtered,
                "scope_filtered_object_route_count": object_filtered,
                "declared_subject_families": rule["subject_families"],
                "declared_object_families": rule["object_families"],
                "absent_declared_subject_families": subject_absent,
                "absent_declared_object_families": object_absent,
                "expert_relation_guidance": rule.get("expert_relation_guidance") or [],
                "expert_relation_guidance_layer": rule.get("guidance_layer") or "registry_only",
                "endpoint_gap_note": rule.get("endpoint_gap_note"),
                "rule_semantics": rule.get("semantics"),
                "source_relation_id": None,
                "expert_catalog_declared": False,
                "knowledge_driven_planning_declared": True,
            }
            for side, candidates, types in (("subject", subject, row["domain"]), ("object", object_, row["range"])):
                if candidates:
                    continue
                endpoint_gaps.append({
                    "scope": profile_id, "rule_id": rule_id, "canonical_predicate": predicate, "side": side,
                    "endpoint_record_types": sorted(types),
                    "record_types_without_any_registry_binding": sorted(types - bindable_types),
                    "gap": "RULE_ENDPOINT_UNGROUNDED_IN_DOCUMENT",
                    "is_document_fact": False,
                })

            key = (predicate, frozenset(item["route_task_id"] for item in subject),
                   frozenset(item["route_task_id"] for item in object_))
            if key in planned_keys:
                skips.append({"scope": profile_id, "rule_id": rule_id, "canonical_predicate": predicate,
                              "duplicate_of_profile": planned_keys[key],
                              "skip_reason": "RULE_TASK_DUPLICATES_ALREADY_PLANNED_EDGE"})
                continue
            planned_keys[key] = profile_id

            notes: list[str] = []
            if not subject and not object_:
                status = NOT_GROUNDED
                notes.append("NO_DECLARED_FAMILY_ROUTE_GROUNDS_EITHER_ENDPOINT")
            elif not subject or not object_:
                status = GROUNDED_ONE
                missing = "subject" if not subject else "object"
                notes.append(f"MISSING_ENDPOINT_CANDIDATE: {missing}")
                missing_types = row["domain"] if not subject else row["range"]
                never_bound = sorted(missing_types - bindable_types)
                if never_bound:
                    notes.append(f"{missing.upper()}_RECORD_TYPE_NOT_INSTANCE_BOUNDABLE_FROM_ANY_REGISTRY_FAMILY")
            else:
                distinct = {(item["route_task_id"], other["route_task_id"]) for item in subject for other in object_
                            if item["route_task_id"] != other["route_task_id"]}
                if distinct:
                    status = GROUNDED_BOTH
                else:
                    status = NEEDS_SECOND
                    notes.append("ONLY_ONE_DISTINCT_ENDPOINT_INSTANCE_IN_DOCUMENT")
            sequence += 1
            tasks.append(_task_row(base, status=status, subject=subject, object_=object_,
                                   notes=notes, sequence=sequence, document_id=document_id,
                                   warning=f"Planned by expert knowledge rule {rule_id}; the declared expert relation is retrieval guidance, not an extracted paper relation."))
    return tasks, skips, endpoint_gaps


def plan_extraction_tasks(*, document_id: str, contract: dict[str, dict], bindings: dict[str, dict],
                          catalog_tasks_by_profile: dict[str, list[dict]], routes: list[dict],
                          catalog_skipped_by_profile: dict[str, list[dict]] | None = None,
                          rules_by_profile: dict[str, list[dict]] | None = None,
                          planning_metadata: dict | None = None) -> dict:
    candidates, unbound_families = endpoint_candidates(routes, bindings)
    tasks: list[dict] = []
    skips: list[dict] = []
    for profile_id, catalog_tasks in sorted((catalog_tasks_by_profile or {}).items()):
        for item in catalog_tasks:
            source_id = item.get("source_relation_id")
            predicate = item.get("canonical_predicate")
            base = {
                "profile_id": profile_id,
                "source_relation_id": source_id,
                "canonical_predicate": predicate,
                "crosswalk_source_domain": item.get("subject_type"),
                "crosswalk_source_range": item.get("object_type"),
                "mapping_status": item.get("mapping_status"),
                "directionality": item.get("directionality"),
                "guardrail": item.get("guardrail"),
                "qualifier_handling": item.get("qualifier_handling"),
                "expert_catalog_declared": True,
            }
            row = contract.get(predicate or "")
            if not row:
                skips.append({"scope": profile_id, "source_relation_id": source_id,
                              "canonical_predicate": predicate,
                              "skip_reason": "PREDICATE_NOT_IN_SCHEMA_CONTRACT"})
                continue
            if row["layer"] != DOCUMENT_INSTANCE_LAYER:
                skips.append({"scope": profile_id, "source_relation_id": source_id,
                              "canonical_predicate": predicate, "predicate_layer": row["layer"],
                              "skip_reason": "REGISTRY_ONLY_PREDICATE_NOT_DOCUMENT_FACT"})
                continue
            base["schema_domain"] = sorted(row["domain"])
            base["schema_range"] = sorted(row["range"])
            base["predicate_layer"] = row["layer"]
            base["endpoint_contract_reconciliation"] = {
                "source_domain_in_schema_domain": item.get("subject_type") in row["domain"],
                "source_range_in_schema_range": item.get("object_type") in row["range"],
            }
            subject = _select(candidates, row["domain"])
            object_ = _select(candidates, row["range"])
            notes: list[str] = []
            reconciliation = base["endpoint_contract_reconciliation"]
            if not reconciliation["source_domain_in_schema_domain"] or not reconciliation["source_range_in_schema_range"]:
                notes.append("CROSSWALK_SOURCE_TYPE_NOT_IN_SCHEMA_ENDPOINT_UNION")
            if not subject and not object_:
                status = NOT_GROUNDED
                notes.append("NO_REGISTRY_HIT_RESOLVES_TO_EITHER_ENDPOINT_TYPE")
            elif not subject or not object_:
                status = GROUNDED_ONE
                notes.append(f"MISSING_ENDPOINT_CANDIDATE: {'subject' if not subject else 'object'}")
            else:
                distinct = {(s["route_task_id"], o["route_task_id"]) for s in subject for o in object_
                            if s["route_task_id"] != o["route_task_id"]}
                if distinct:
                    status = GROUNDED_BOTH
                else:
                    status = NEEDS_SECOND
                    notes.append("ONLY_ONE_DISTINCT_ENDPOINT_INSTANCE_IN_DOCUMENT")
            tasks.append(_task_row(base, status=status, subject=subject, object_=object_,
                                   notes=notes, sequence=len(tasks) + 1, document_id=document_id))

    for profile_id, dropped in sorted((catalog_skipped_by_profile or {}).items()):
        for item in dropped:
            skips.append({"scope": profile_id, **item})

    planned_keys = {(task["canonical_predicate"],
                     frozenset(candidate["route_task_id"] for candidate in task["subject_candidates"]),
                     frozenset(candidate["route_task_id"] for candidate in task["object_candidates"])):
                    task["profile_id"] for task in tasks}
    rule_tasks, rule_skips, rule_gaps = plan_knowledge_driven_tasks(
        document_id=document_id, contract=contract, bindings=bindings, routes=routes,
        rules_by_profile=rules_by_profile, planned_keys=planned_keys, start_sequence=len(tasks))
    tasks.extend(rule_tasks)
    skips.extend(rule_skips)

    planned_predicates = {task["canonical_predicate"] for task in tasks}
    gaps = catalog_gap_suggestions(contract, candidates, planned_predicates)
    return {
        "document_id": document_id,
        "planner_version": PLANNER_VERSION,
        "knowledge_driven_planning": planning_metadata or {"declared": False},
        "knowledge_driven_rules_in_scope": sum(len(rows) for rows in (rules_by_profile or {}).values()),
        "knowledge_driven_endpoint_gaps": rule_gaps,
        "endpoint_candidates_by_record_type": {k: len(v) for k, v in sorted(candidates.items())},
        "routes_without_schema_binding": unbound_families,
        "extraction_tasks": tasks,
        "extraction_task_skips": skips,
        "expert_catalog_gap_suggestions": gaps,
        "extraction_task_summary": summarize_tasks(tasks, skips, gaps, routes, candidates),
        "llm_called": False,
    }


def catalog_gap_suggestions(contract: dict[str, dict], candidates: dict[str, list[dict]],
                            planned_predicates: set[str], *, limit: int = 40) -> list[dict]:
    """Document-instance predicates reachable from routed hits but absent from the profile
    catalog. Reported for expert review; never prompt-eligible and never added to the catalog."""
    rows: list[dict] = []
    for predicate, row in sorted(contract.items()):
        if row["layer"] != DOCUMENT_INSTANCE_LAYER or predicate in planned_predicates:
            continue
        subject_types = sorted(row["domain"] & set(candidates))
        object_types = sorted(row["range"] & set(candidates))
        if not subject_types and not object_types:
            continue
        rows.append({
            "canonical_predicate": predicate,
            "schema_domain": sorted(row["domain"]),
            "schema_range": sorted(row["range"]),
            "grounded_subject_record_types": subject_types,
            "grounded_object_record_types": object_types,
            "expert_catalog_declared": False,
            "prompt_eligible": False,
            "status": "REACHABLE_FROM_ROUTED_HITS_BUT_NOT_IN_PROFILE_CATALOG",
        })
    return rows[:limit]


def summarize_tasks(tasks: list[dict], skips: list[dict], gaps: list[dict], routes: list[dict],
                    candidates: dict[str, list[dict]]) -> dict:
    status_counts = Counter(task["task_status"] for task in tasks)
    rule_tasks = [task for task in tasks if task.get("task_kind") == KNOWLEDGE_DRIVEN_TASK_KIND]
    rule_status_counts = Counter(task["task_status"] for task in rule_tasks)
    return {
        "routes_in_scope": len(routes),
        "task_count": len(tasks),
        "catalog_planned_task_count": len(tasks) - len(rule_tasks),
        "knowledge_driven_task_count": len(rule_tasks),
        "knowledge_driven_prompt_eligible_count": sum(1 for task in rule_tasks if task["prompt_eligible"]),
        "knowledge_driven_status_counts": dict(sorted(rule_status_counts.items())),
        "prompt_eligible_task_count": sum(1 for task in tasks if task["prompt_eligible"]),
        "grounded_both_endpoints": status_counts.get(GROUNDED_BOTH, 0),
        "needs_second_distinct_endpoint": status_counts.get(NEEDS_SECOND, 0),
        "one_endpoint_grounded": status_counts.get(GROUNDED_ONE, 0),
        "not_grounded_in_document": status_counts.get(NOT_GROUNDED, 0),
        "skip_count": len(skips),
        "skip_reason_counts": dict(sorted(Counter(item["skip_reason"] for item in skips).items())),
        "knowledge_driven_skip_count": sum(1 for item in skips if item.get("rule_id")),
        "catalog_gap_suggestion_count": len(gaps),
        "knowledge_driven_endpoint_gap_count": sum(1 for task in rule_tasks
                                                   if not task["subject_candidates"] or not task["object_candidates"]),
        "grounded_record_type_count": len(candidates),
        "tasks_are_plans_not_facts": True,
    }


def reconcile_relation_cues(relation_candidates: list[dict], tasks: list[dict]) -> dict:
    """Compare the legacy fixed cue map with the catalog-driven plan (evidence for GAP-02)."""
    tasks_by_source: dict[str, list[str]] = {}
    for task in tasks:
        # Knowledge-driven rules are planned from expert rules, not from a catalog relation id,
        # so they are kept out of the cue reconciliation evidence.
        if task.get("task_kind") == KNOWLEDGE_DRIVEN_TASK_KIND:
            continue
        tasks_by_source.setdefault(task["source_relation_id"], []).append(task["task_id"])
    cues_by_source: dict[str, int] = {}
    for candidate in relation_candidates:
        source_id = candidate.get("source_relation_id") or ""
        cues_by_source[source_id] = cues_by_source.get(source_id, 0) + 1
    rows = []
    for source_id in sorted(set(cues_by_source) | set(tasks_by_source)):
        if source_id in cues_by_source and source_id in tasks_by_source:
            status = "CUE_AND_PLANNED_TASK"
        elif source_id in cues_by_source:
            status = "CUE_WITHOUT_PLANNED_TASK"
        else:
            status = "PLANNED_TASK_WITHOUT_CUE"
        rows.append({"source_relation_id": source_id, "cue_hit_count": cues_by_source.get(source_id, 0),
                     "planned_task_ids": tasks_by_source.get(source_id, []), "reconciliation": status})
    return {
        "cue_source_relation_count": len(cues_by_source),
        "planned_source_relation_count": len(tasks_by_source),
        "rows": rows,
        "counts": {status: sum(1 for row in rows if row["reconciliation"] == status)
                   for status in ("CUE_AND_PLANNED_TASK", "CUE_WITHOUT_PLANNED_TASK", "PLANNED_TASK_WITHOUT_CUE")},
    }
