"""Targeted evidence localization for planned extraction tasks (P5-S02.4).

The task planner says which relation should be checked and which endpoint is still ungrounded, but
not where the missing evidence sits. This module answers that against the document IR: grounded
endpoints are traced to their route mentions and exact element offsets, a missing endpoint role is
searched with the registry aliases that bind to that endpoint's record type, and each located piece
of evidence carries a re-verifiable substring assertion plus its element/table/figure/page kind.
Located evidence is retrieval support for the extraction call and for review; it is never a paper
fact by itself.
"""

from __future__ import annotations

import re

EVIDENCE_STATUS_COMPLETE = "EVIDENCE_LOCATED_IN_CHUNK"
EVIDENCE_STATUS_SIBLING = "EVIDENCE_LOCATED_IN_SIBLING_CHUNK"
EVIDENCE_STATUS_OUTSIDE_CHUNK = "EVIDENCE_LOCATED_OUTSIDE_CHUNK_PLAN"
EVIDENCE_STATUS_NOT_GROUNDED = "EVIDENCE_NOT_GROUNDED_AND_NOT_FOUND"

KIND_ORDER = ("TABLE_CELL", "TABLE", "FIGURE", "CAPTION", "PARAGRAPH", "HEADING")


def split_types(value) -> set[str]:
    return {part.strip() for part in str(value or "").split("|") if part.strip()}


def build_endpoint_alias_index(schema: dict, terms: list[dict], *, limit: int = 60) -> dict[str, list[dict]]:
    """Record type -> registry surface forms that could evidence it, taken only from bindings."""
    families_by_type: dict[str, set[str]] = {}
    for row in schema.get("registry_instance_bindings") or []:
        family = row.get("registry_family")
        if not family:
            continue
        for record_type in split_types(row.get("instance_record_type")):
            families_by_type.setdefault(record_type, set()).add(family)

    index: dict[str, list[dict]] = {}
    for term in terms:
        family = term.get("registry_family") or term.get("registry_id")
        label = term.get("canonical_label")
        forms: list[str] = []
        if isinstance(label, dict):
            forms.extend(str(value) for value in label.values() if value)
        elif label:
            forms.append(str(label))
        if term.get("original_label"):
            forms.append(str(term["original_label"]))
        for alias in term.get("aliases") or []:
            forms.append(str(alias.get("value")) if isinstance(alias, dict) else str(alias))
        for record_type, families in families_by_type.items():
            if family not in families:
                continue
            bucket = index.setdefault(record_type, [])
            for form in dict.fromkeys(item.strip() for item in forms if item and item.strip()):
                if any(row["form"].lower() == form.lower() for row in bucket):
                    continue
                if len(bucket) >= limit:
                    break
                bucket.append({"form": form, "registry_family": family,
                               "registry_id": term.get("registry_id", family), "term_id": term.get("term_id")})
    return {key: sorted(value, key=lambda row: (-len(row["form"]), row["form"])) for key, value in index.items()}


def element_index(ir: dict) -> dict[str, dict]:
    return {element["element_id"]: element for element in ir.get("elements", []) if element.get("element_id")}


def _anchor_row(element: dict, start: int | None, end: int | None, form: str) -> dict:
    text = str(element.get("text", ""))
    quote = text[start:end] if start is not None and end is not None else ""
    return {
        "element_id": element.get("element_id"),
        "element_type": element.get("element_type"),
        "page": element.get("page"),
        "locator": (element.get("source_anchor") or {}).get("locator"),
        "matched_form": form,
        "offset": [start, end],
        "verbatim_quote": quote,
        "context": text[max(0, (start or 0) - 160):(end or len(text)) + 220],
    }


def endpoint_evidence(route: dict | None, elements: dict[str, dict], chunk_element_ids: set[str]) -> tuple[list[dict], bool]:
    """Exact-offset evidence for a grounded endpoint plus whether any of it is inside the chunk."""
    rows: list[dict] = []
    if not route:
        return rows, False
    for mention in route.get("mentions", []) or []:
        anchor = mention.get("source_anchor") or {}
        element = elements.get(anchor.get("element_id", ""))
        form = str(mention.get("surface_form") or "")
        if not element or not form:
            continue
        start, end = mention.get("source_start"), mention.get("source_end")
        if start is not None and end is not None and element.get("text", "")[start:end] != form:
            # Offsets come from the element scan, so a mismatch means this anchor is not verifiable.
            match = re.search(re.escape(form), str(element.get("text", "")), re.IGNORECASE)
            start, end = (match.start(), match.end()) if match else (None, None)
        row = _anchor_row(element, start, end, form)
        row["in_chunk"] = element.get("element_id") in chunk_element_ids
        row["verified_verbatim"] = bool(row["verbatim_quote"]) and row["verbatim_quote"].lower() == form.lower()
        rows.append(row)
    return rows, any(row["in_chunk"] for row in rows)


def search_missing_endpoint(role: str, task: dict, elements: dict[str, dict], alias_index: dict[str, list[dict]],
                            *, chunk_element_ids: set[str], limit: int = 4) -> dict:
    record_types = sorted(split_types("|".join(task.get("schema_domain") or [])) if role == "subject"
                          else split_types("|".join(task.get("schema_range") or [])))
    forms: list[dict] = []
    for record_type in record_types:
        forms.extend(alias_index.get(record_type, []))
    hits: list[dict] = []
    for entry in forms:
        needle = entry["form"].lower()
        pattern = re.compile(re.escape(entry["form"]), re.IGNORECASE)
        for element in elements.values():
            text = str(element.get("text", ""))
            if not text or needle not in text.lower():
                continue
            match = pattern.search(text)
            if not match:
                continue
            row = _anchor_row(element, match.start(), match.end(), entry["form"])
            row["in_chunk"] = element.get("element_id") in chunk_element_ids
            row["verified_verbatim"] = True
            row["registry_term"] = f"{entry['registry_id']}:{entry['term_id']}"
            row["registry_family"] = entry["registry_family"]
            hits.append(row)
            if len(hits) >= limit:
                break
        if len(hits) >= limit:
            break
    kinds = sorted({row["element_type"] for row in hits}, key=lambda kind: KIND_ORDER.index(kind) if kind in KIND_ORDER else 99)
    return {
        "missing_role": role,
        "expected_record_types": record_types,
        "registry_surface_forms_probed": len(forms),
        "located": bool(hits),
        "located_in_chunk": any(row["in_chunk"] for row in hits),
        "located_element_types": kinds,
        "evidence": hits,
    }


def locate_task_evidence(task: dict, *, routes_by_id: dict[str, dict], elements: dict[str, dict],
                         chunk_element_ids: set[str], alias_index: dict[str, list[dict]]) -> dict:
    subject_rows, subject_in_chunk = [], False
    for candidate in task.get("subject_candidates", []):
        rows, flag = endpoint_evidence(routes_by_id.get(candidate.get("route_task_id", "")), elements, chunk_element_ids)
        subject_rows.extend(rows)
        subject_in_chunk = subject_in_chunk or flag
    object_rows, object_in_chunk = [], False
    for candidate in task.get("object_candidates", []):
        rows, flag = endpoint_evidence(routes_by_id.get(candidate.get("route_task_id", "")), elements, chunk_element_ids)
        object_rows.extend(rows)
        object_in_chunk = object_in_chunk or flag

    missing_roles = []
    if not task.get("subject_candidates"):
        missing_roles.append("subject")
    if not task.get("object_candidates"):
        missing_roles.append("object")
    searches = [search_missing_endpoint(role, task, elements, alias_index, chunk_element_ids=chunk_element_ids)
                for role in missing_roles]
    found_in_chunk = any(row["located_in_chunk"] for row in searches)
    found_anywhere = any(row["located"] for row in searches)

    if missing_roles:
        status = EVIDENCE_STATUS_SIBLING if found_in_chunk else (
            EVIDENCE_STATUS_OUTSIDE_CHUNK if found_anywhere else EVIDENCE_STATUS_NOT_GROUNDED)
    elif subject_rows and object_rows:
        status = EVIDENCE_STATUS_COMPLETE if (subject_in_chunk and object_in_chunk) else EVIDENCE_STATUS_OUTSIDE_CHUNK
    else:
        status = EVIDENCE_STATUS_NOT_GROUNDED
    all_rows = subject_rows + object_rows + [hit for row in searches for hit in row["evidence"]]
    verified = sum(1 for row in all_rows if row.get("verified_verbatim"))
    return {
        "task_id": task.get("task_id"),
        "canonical_predicate": task.get("canonical_predicate"),
        "source_relation_id": task.get("source_relation_id"),
        "profile_id": task.get("profile_id"),
        "task_status": task.get("task_status"),
        "evidence_status": status,
        "missing_endpoint_roles": missing_roles,
        "subject_evidence": subject_rows[:6],
        "object_evidence": object_rows[:6],
        "missing_endpoint_search": searches,
        "evidence_row_count": len(all_rows),
        "verified_evidence_count": verified,
        "unverified_evidence_count": len(all_rows) - verified,
        "anchor_element_ids": sorted({row["element_id"] for row in subject_rows + object_rows if row.get("element_id")}),
        "table_or_figure_evidence": sorted({row["element_type"] for row in subject_rows + object_rows
                                            if row.get("element_type") in ("TABLE", "TABLE_CELL", "FIGURE", "CAPTION")}),
        "is_document_fact": False,
    }


def locate_document_evidence(plan: dict, ir: dict, *, chunk_element_ids: set[str] | None = None,
                             alias_index: dict[str, list[dict]] | None = None,
                             schema: dict | None = None, terms: list[dict] | None = None) -> dict:
    routes_by_id = {route["route_task_id"]: route for route in plan.get("routes", [])}
    elements = element_index(ir)
    if alias_index is None:
        alias_index = build_endpoint_alias_index(schema or {}, terms or [])
    chunk_ids = chunk_element_ids if chunk_element_ids is not None else set(elements)
    task_plan = plan.get("extraction_task_plan", {})
    rows = [locate_task_evidence(task, routes_by_id=routes_by_id, elements=elements,
                                 chunk_element_ids=chunk_ids, alias_index=alias_index)
            for task in task_plan.get("extraction_tasks", []) if task.get("prompt_eligible")]
    status_counts: dict[str, int] = {}
    for row in rows:
        status_counts[row["evidence_status"]] = status_counts.get(row["evidence_status"], 0) + 1
    verified = sum(row["verified_evidence_count"] for row in rows)
    total_rows = sum(row["evidence_row_count"] for row in rows)
    return {
        "document_id": plan.get("document_id"),
        "parent_document_id": plan.get("parent_document_id"),
        "llm_called": False,
        "tasks_in_scope": len(rows),
        "status_counts": dict(sorted(status_counts.items())),
        "evidence_rows_total": total_rows,
        "evidence_rows_verified_verbatim": verified,
        "evidence_rows_unverified": total_rows - verified,
        "elements_indexed": len(elements),
        "chunk_element_count": len(chunk_ids),
        "tasks": rows,
        "notes": ["Located evidence is retrieval support and review material, not an extracted paper relation."],
    }


def compact_evidence_report(report: dict) -> dict:
    """Per-chunk persistable form: statuses and anchors without repeated context blobs."""
    tasks = []
    for row in report.get("tasks", []):
        tasks.append({
            "task_id": row["task_id"],
            "canonical_predicate": row["canonical_predicate"],
            "profile_id": row["profile_id"],
            "task_status": row["task_status"],
            "evidence_status": row["evidence_status"],
            "missing_endpoint_roles": row["missing_endpoint_roles"],
            "anchor_element_ids": row["anchor_element_ids"],
            "table_or_figure_evidence": row["table_or_figure_evidence"],
            "evidence_row_count": row["evidence_row_count"],
            "verified_evidence_count": row["verified_evidence_count"],
            "unverified_evidence_count": row["unverified_evidence_count"],
            "located_missing_forms": [hit["matched_form"] for search in row["missing_endpoint_search"]
                                      for hit in search["evidence"]][:6],
            "is_document_fact": False,
        })
    compact = {key: value for key, value in report.items() if key != "tasks"}
    compact["tasks"] = tasks
    return compact
