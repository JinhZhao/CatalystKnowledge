"""Six-state knowledge coverage ruler (P5-S02.6 U11, offline and deterministic).

PI §5 requires a cross-check of *planned tasks* against *located evidence* against *final results*. A count of
injected directives does not answer that question, so this module assigns every planned task of a chunk to
exactly one of six observable states and, separately, proves that no scientific fact was produced without
evidence.

Only artifact fields are read: the route plan's extraction task rows (planned), the chunk artifact's
`knowledge_channels` block (what actually entered the request), and the payload (what the model returned).
Nothing here calls a model, and a gap is reported as a gap rather than smoothed over.

Coverage is deliberately strict. A planned task counts as COVERED only when the output contains a relation
carrying *that directive's predicate* whose evidence overlaps the located snippets. Citing the same paragraph
for a different predicate is evidence reuse, not an answer, so it stays SENT_BUT_NOT_ADDRESSED and lands on
the directed supplement list; the older, looser route is still reported per task as `legacy_route` so the two
rulers can be reconciled instead of silently replaced.
"""
from __future__ import annotations

import collections
import json
import re

COVERED_IN_CHUNK_EVIDENCE = "COVERED_IN_CHUNK_EVIDENCE"
COVERED_BY_OFF_CHUNK_EVIDENCE = "COVERED_BY_OFF_CHUNK_EVIDENCE"
EXPLICIT_UNRESOLVED_WITH_REASON = "EXPLICIT_UNRESOLVED_WITH_REASON"
SENT_BUT_NOT_ADDRESSED = "SENT_BUT_NOT_ADDRESSED"
SENT_BUT_CHUNK_OUTPUT_EMPTY = "SENT_BUT_CHUNK_OUTPUT_EMPTY"
NOT_SENT_TO_REQUEST = "NOT_SENT_TO_REQUEST"

COVERAGE_STATES = (COVERED_IN_CHUNK_EVIDENCE, COVERED_BY_OFF_CHUNK_EVIDENCE, EXPLICIT_UNRESOLVED_WITH_REASON,
                   SENT_BUT_NOT_ADDRESSED, SENT_BUT_CHUNK_OUTPUT_EMPTY, NOT_SENT_TO_REQUEST)

# A task that never reached the request is only a defect if the plan marked it prompt-eligible.
NOT_SENT_REASONS = ("not_prompt_eligible", "no_evidence_row", "not_relevant_to_chunk")

QUOTE_KEYS = ("quote", "source_quote", "text", "verbatim")
# The model free-stylizes the explanation field of an unresolved filing, so reading only `details` reports a
# false gap (the same alias trap that once made anchor quotes look absent).
EXPLANATION_KEYS = ("details", "detail", "note", "message", "claim_text")


def norm_text(value) -> str:
    """Whitespace- and hyphen-insensitive form: MinerU text keeps PDF line-break hyphenation."""
    return re.sub(r"[\s\u00ad\ufeff-]+", "", str(value or "")).casefold()


def _element_text(element: dict) -> str:
    return str(element.get("text") or "".join(str(cell.get("text", ""))
                                              for cell in element.get("cells") or []))


def ir_element_texts(ir: dict) -> dict[str, str]:
    """element_id -> text, for verbatim rechecks of anchors against the original document."""
    texts: dict[str, str] = {}
    for element in (ir or {}).get("elements") or []:
        if isinstance(element, dict) and element.get("element_id"):
            texts[element["element_id"]] = _element_text(element)
    if not texts:
        for page in (ir or {}).get("pages") or []:
            for element in (page or {}).get("elements") or []:
                if isinstance(element, dict) and element.get("element_id"):
                    texts[element["element_id"]] = _element_text(element)
    return texts


def read_chunk(artifact: dict, stage: str) -> dict:
    """One view over the two artifact shapes the stages write (extraction lists, recovery int counters)."""
    payload = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else None
    if payload is None:
        counters = {key: artifact.get(key) for key in ("records", "relations", "unresolved")}
        if any(isinstance(value, int) for value in counters.values()):
            # A summary row carries counts, not content. Classifying it would invent a coverage state
            # for a payload the ruler never sees.
            raise ValueError(f"artifact for {artifact.get('document_id')}/{artifact.get('profile_id')}/"
                             f"chunk_{artifact.get('chunk_id')} has integer {sorted(counters)} counters but no "
                            f"payload; read the chunk artifact, not the manifest row")
        payload = artifact
    channels = artifact.get("knowledge_channels") or {}
    records = [r for r in (payload.get("records") or []) if isinstance(r, dict)]
    relations = [r for r in (payload.get("relations") or []) if isinstance(r, dict)]
    unresolved = [u for u in (payload.get("unresolved") or []) if isinstance(u, dict)]
    return {
        "stage": stage,
        "document_id": artifact.get("document_id"),
        "profile_id": artifact.get("profile_id"),
        "chunk_id": artifact.get("chunk_id"),
        "status": artifact.get("status"),
        "error": artifact.get("error"),
        "channels": channels,
        "directives": [d for d in (channels.get("task_directives") or []) if isinstance(d, dict)],
        "snippets": {s.get("snippet_id"): s for s in (channels.get("evidence_snippets") or []) if isinstance(s, dict)},
        "channel_stats": channels.get("channel_stats") or artifact.get("knowledge_channel_stats") or {},
        "evidence_rows": {t.get("task_id"): t for t in ((artifact.get("evidence_localization") or {}).get("tasks") or [])
                          if isinstance(t, dict)},
        "records": records,
        "relations": relations,
        "unresolved": unresolved,
        "chunk_element_ids": set(artifact.get("source_element_ids") or []),
        "citable_element_ids": set(artifact.get("citable_element_ids") or artifact.get("source_element_ids") or []),
    }


def _anchors(item: dict) -> list[dict]:
    return [a for a in (item or {}).get("source_anchors") or [] if isinstance(a, dict)]


def _output_is_empty(view: dict) -> bool:
    return not (view["records"] or view["relations"] or view["unresolved"])


def _directive_elements(view: dict, directive: dict) -> tuple[set[str], set[str]]:
    ids = {ref.get("snippet_id") for ref in directive.get("snippet_refs") or [] if isinstance(ref, dict)}
    elements = {view["snippets"][sid]["element_id"] for sid in ids if sid in view["snippets"]}
    off_chunk = {view["snippets"][sid]["element_id"] for sid in ids
                 if sid in view["snippets"] and not view["snippets"][sid].get("in_chunk")}
    return elements, off_chunk


def _record_index(view: dict) -> dict[str, dict]:
    return {r.get("record_id"): r for r in view["records"] if r.get("record_id")}


def _relation_supports(view: dict, directive: dict, elements: set[str]) -> dict | None:
    """A relation carrying this directive's predicate whose evidence overlaps the located snippets."""
    predicate = directive.get("predicate")
    if not predicate:
        return None
    records = _record_index(view)
    for relation in view["relations"]:
        if relation.get("predicate") != predicate:
            continue
        anchor_ids = {a.get("element_id") for a in _anchors(relation)}
        for ref in (relation.get("subject_ref"), relation.get("object_ref")):
            record = records.get(ref)
            if record:
                anchor_ids |= {a.get("element_id") for a in _anchors(record)}
        if not elements or (anchor_ids & elements):
            return relation
    return None


def _form_support(view: dict, directive: dict, elements: set[str]) -> dict | None:
    """Any record/relation that cites this directive's located evidence, whatever predicate it chose."""
    cited: list[tuple[str, str]] = []
    for item in view["records"] + view["relations"]:
        kind = "record" if "record_type" in item else "relation"
        for anchor in _anchors(item):
            if anchor.get("element_id") in elements:
                cited.append((kind, item.get("record_id") or item.get("relation_id")))
    if not cited:
        return None
    forms = [f for f in (directive.get("subject_surface_forms") or []) +
             (directive.get("object_surface_forms") or []) if isinstance(f, str) and f.strip()]
    blob = norm_text(json.dumps({"r": view["records"], "e": view["relations"]}, ensure_ascii=False))
    return {"citations": cited[:12], "citation_count": len(cited),
            "surface_form_present": any(norm_text(f) in blob for f in forms)}


def unresolved_explanation(item: dict) -> tuple[str | None, str]:
    """(key used, text) for an unresolved filing, so an alias key is not counted as a missing reason."""
    for key in EXPLANATION_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return key, value.strip()
    return None, ""


def _filed(view: dict, task_id: str) -> dict | None:
    for item in view["unresolved"]:
        if item.get("task_id") == task_id:
            return item
    return None


def legacy_handling(view: dict, directive: dict, cited_elements: collections.Counter,
                    emitted_predicates: set[str], unresolved_blob: str) -> str:
    """Reproduce the U10b closed-ledger route for the same directive, so the two rulers can be reconciled.

    The U10b report matched task ids by substring over the serialized unresolved list; this ruler matches the
    `task_id` field exactly. Keeping both makes any over-count in the closed figure visible instead of hidden.
    """
    elements, off_chunk = _directive_elements(view, directive)
    cited = {e for e in elements if cited_elements.get(e)}
    off_cited = cited & off_chunk
    task_id = directive.get("task_id")
    if cited:
        return "cited_located_evidence"
    if off_cited:
        return "cited_off_chunk_evidence"
    if directive.get("predicate") and directive["predicate"] in emitted_predicates:
        return "predicate_emitted"
    if task_id and task_id in unresolved_blob:
        return "filed_unresolved"
    return "silent_miss"


def unit_coverage(view: dict, cited_elements: collections.Counter) -> dict:
    """How much of the chunk's own text reached the output — task coverage can be full while units stay unused."""
    units = {e for e in view["chunk_element_ids"] if e}
    cited = {e for e in cited_elements if e in units}
    return {"source_units": len(units), "cited_units": len(cited),
            "uncited_units": sorted(units - cited),
            "cited_ratio": round(len(cited) / len(units), 4) if units else None}


def classify_chunk(*, planned_tasks: list[dict], artifact: dict, stage: str = "extract",
                   ir_texts: dict[str, str] | None = None) -> dict:
    """Assign every planned task of one chunk to one coverage state."""
    view = read_chunk(artifact, stage)
    empty = _output_is_empty(view)
    planned_ids = [t.get("task_id") for t in planned_tasks or [] if t.get("task_id")]
    directives = {d.get("task_id"): d for d in view["directives"]}
    evidence_rows = view["evidence_rows"]
    cited_elements = collections.Counter()
    for item in view["records"] + view["relations"]:
        for anchor in _anchors(item):
            if anchor.get("element_id"):
                cited_elements[anchor["element_id"]] += 1
    emitted_predicates = {r.get("predicate") for r in view["relations"] if r.get("predicate")}
    unresolved_blob = json.dumps(view["unresolved"], ensure_ascii=False)

    rows = []
    for task in planned_tasks or []:
        task_id = task.get("task_id")
        if not task_id:
            continue
        directive = directives.get(task_id)
        if directive is None:
            if not task.get("prompt_eligible"):
                reason = "not_prompt_eligible"
            elif task_id not in evidence_rows:
                reason = "no_evidence_row"
            else:
                reason = "not_relevant_to_chunk"
            rows.append({"task_id": task_id, "state": NOT_SENT_TO_REQUEST, "not_sent_reason": reason,
                         "predicate": task.get("canonical_predicate"),
                         "evidence_status": (evidence_rows.get(task_id) or {}).get("evidence_status"),
                         "signals": []})
            continue

        elements, off_chunk = _directive_elements(view, directive)
        filed = _filed(view, task_id)
        relation = _relation_supports(view, directive, elements)
        support = _form_support(view, directive, elements)
        if empty:
            state = SENT_BUT_CHUNK_OUTPUT_EMPTY
            signals = []
        elif relation is not None:
            cited_off = bool({a.get("element_id") for a in _anchors(relation)} & (off_chunk or set()))
            state = COVERED_BY_OFF_CHUNK_EVIDENCE if cited_off else COVERED_IN_CHUNK_EVIDENCE
            signals = [{"kind": "relation", "relation_id": relation.get("relation_id"),
                        "predicate": relation.get("predicate"),
                        "anchors": sorted({a.get("element_id") for a in _anchors(relation) if a.get("element_id")})}]
        elif filed is not None:
            # An unresolved filing names this task_id, so it outranks generic evidence reuse: other records may
            # cite the same paragraph while the directed predicate itself was declined (PI §5 asks for the task,
            # not for the paragraph).
            state = EXPLICIT_UNRESOLVED_WITH_REASON
            explanation_key, _text = unresolved_explanation(filed)
            signals = [{"kind": "unresolved", "reason": filed.get("reason"), "explanation_key": explanation_key}]
            if support is not None:
                signals.append({"kind": "generic_citation_not_credited", "predicate": directive.get("predicate"),
                                "citation_count": support["citation_count"],
                                "note": "other records cite this directive's located evidence, but they carry a "
                                        "different predicate, so the directed task was not answered"})
        elif support is not None:
            # The paragraph was used, but for a different predicate: that is evidence reuse, not an answer
            # to the directed question, so it stays a gap the supplement pass has to close.
            state = SENT_BUT_NOT_ADDRESSED
            signals = [{"kind": "generic_citation_not_credited", "predicate": directive.get("predicate"),
                        "citation_count": support["citation_count"],
                        "surface_form_present": support["surface_form_present"],
                        "citations": support["citations"][:6],
                        "note": "other records cite this directive's located evidence, but no relation carries "
                                "the requested predicate, so the directed task was not answered"}]
        else:
            state = SENT_BUT_NOT_ADDRESSED
            predicate_only = (bool(directive.get("predicate"))
                              and directive["predicate"] in emitted_predicates)
            signals = ([{"kind": "predicate_emitted_without_directed_evidence",
                         "predicate": directive.get("predicate"),
                         "note": "a relation carries this predicate but cites none of the located evidence, "
                                 "so the directed task itself was not worked through"}]
                        if predicate_only else [])
        if state == EXPLICIT_UNRESOLVED_WITH_REASON and not any(
                s.get("kind") == "unresolved" and s.get("explanation_key") for s in signals):
            # PI §5: an unresolved item must say why, in terms a reviewer can check.
            signals.append({"kind": "missing_explanation", "task_id": task_id})
        rows.append({"task_id": task_id, "state": state, "predicate": directive.get("predicate"),
                     "task_kind": directive.get("task_kind"),
                     "legacy_route": legacy_handling(view, directive, cited_elements,
                                                     emitted_predicates, unresolved_blob),
                     "evidence_status": directive.get("evidence_status"),
                     "snippet_count": len(directive.get("snippet_refs") or []),
                     "located_element_ids": sorted(elements), "off_chunk_element_ids": sorted(off_chunk),
                     "filed_reason": (filed or {}).get("reason"), "signals": signals})

    counts = collections.Counter(row["state"] for row in rows)
    legacy = collections.Counter(row.get("legacy_route") for row in rows if row.get("legacy_route"))
    not_sent = collections.Counter(row.get("not_sent_reason") for row in rows if row["state"] == NOT_SENT_TO_REQUEST)

    def signal_count(kind: str) -> int:
        return sum(1 for row in rows for sig in row.get("signals") or [] if sig.get("kind") == kind)

    filed_rows = [row for row in rows if row["state"] == EXPLICIT_UNRESOLVED_WITH_REASON]
    diagnostics = {
        "predicate_emitted_without_directed_evidence": signal_count("predicate_emitted_without_directed_evidence"),
        "unresolved_without_explanation": signal_count("missing_explanation"),
        "generic_citation_not_credited": signal_count("generic_citation_not_credited"),
    }
    findings = evidence_free_findings(view, ir_texts or {})
    finding_kinds = collections.Counter(row["kind"] for row in findings)
    return {
        "chunk": f"{view['document_id']}/{view['profile_id']}/chunk_{view['chunk_id']}",
        "document_id": view["document_id"], "profile_id": view["profile_id"], "chunk_id": view["chunk_id"],
        "stage": stage, "status": view["status"], "output_empty": empty,
        "planned_tasks": len(planned_ids), "sent_directives": len(directives),
        "counts": {state: counts.get(state, 0) for state in COVERAGE_STATES},
        "legacy_counts": dict(legacy),
        "not_sent_reasons": {k: v for k, v in not_sent.items() if v},
        "filed_reasons": dict(collections.Counter(row.get("filed_reason") for row in filed_rows)),
        "unit_coverage": unit_coverage(view, cited_elements),
        "diagnostics": diagnostics,
        "finding_kinds": dict(finding_kinds),
        "tasks": rows,
        "evidence_free_findings": findings,
        "unresolved_shape": unresolved_shape(view),
        "terminal_state": terminal_state(view),
    }


def evidence_free_findings(view: dict, ir_texts: dict[str, str]) -> list[dict]:
    """PI §5 red line: no scientific fact without evidence. Anchors must resolve, be citable, and be verbatim."""
    findings = []
    for item in view["records"] + view["relations"]:
        item_id = item.get("record_id") or item.get("relation_id")
        kind = "record" if "record_type" in item else "relation"
        anchors = _anchors(item)
        if not anchors:
            findings.append({"kind": "NO_ANCHOR", "item": item_id, "item_type": kind})
            continue
        for anchor in anchors:
            element_id = anchor.get("element_id")
            if not element_id:
                findings.append({"kind": "ANCHOR_WITHOUT_ELEMENT_ID", "item": item_id, "item_type": kind})
                continue
            if ir_texts and element_id not in ir_texts:
                findings.append({"kind": "ANCHOR_NOT_IN_IR", "item": item_id, "element_id": element_id})
            if view["citable_element_ids"] and element_id not in view["citable_element_ids"]:
                findings.append({"kind": "ANCHOR_OUTSIDE_CITABLE", "item": item_id, "element_id": element_id})
            quote = next((anchor.get(k) for k in QUOTE_KEYS if isinstance(anchor.get(k), str) and anchor[k].strip()), None)
            if quote and ir_texts.get(element_id) is not None and norm_text(quote) not in norm_text(ir_texts[element_id]):
                findings.append({"kind": "QUOTE_NOT_VERBATIM", "item": item_id, "element_id": element_id,
                                 "quote": quote[:90]})
    records = _record_index(view)
    for relation in view["relations"]:
        for side in ("subject_ref", "object_ref"):
            ref = relation.get(side)
            if ref and ref not in records and not str(ref).startswith("UNRESOLVED"):
                findings.append({"kind": "ENDPOINT_WITHOUT_RECORD", "item": relation.get("relation_id"), "side": side,
                                 "ref": ref})
    return findings


def unresolved_shape(view: dict) -> dict:
    """Every unresolved item must carry a reason, and the reason must be checkable (PI §5)."""
    out = {"items": len(view["unresolved"]), "with_reason": 0, "with_explanation": 0, "canonical_details": 0,
           "explanation_keys": collections.Counter(), "missing_reason": [], "missing_explanation": [],
           "missing_explanation_by_reason": collections.Counter()}
    for item in view["unresolved"]:
        task_id = item.get("task_id") or item.get("unresolved_id") or "?"
        if str(item.get("reason") or "").strip():
            out["with_reason"] += 1
        else:
            out["missing_reason"].append(task_id)
        key, _text = unresolved_explanation(item)
        if key:
            out["with_explanation"] += 1
            out["explanation_keys"][key] += 1
            if key == "details":
                out["canonical_details"] += 1
        else:
            out["missing_explanation"].append(task_id)
            out["missing_explanation_by_reason"][str(item.get("reason") or "<no reason>")] += 1
    out["explanation_keys"] = dict(out["explanation_keys"])
    out["missing_explanation_by_reason"] = dict(out["missing_explanation_by_reason"])
    return out


def terminal_state(view: dict) -> dict:
    allowed = {"VALID", "FAILED"}
    return {"status": view["status"], "allowed": view["status"] in allowed,
            "observed_allowed_set": sorted(allowed)}


def directed_supplement_work(reports: list[dict], *, max_tasks_per_chunk: int = 12) -> list[dict]:
    """Turn the coverage gaps into the exact input the recovery engine needs for a directed re-call."""
    work = []
    for report in reports:
        pending = [row for row in report["tasks"]
                   if row["state"] in (SENT_BUT_NOT_ADDRESSED, SENT_BUT_CHUNK_OUTPUT_EMPTY)]
        if not pending:
            continue

        def kind_of(row: dict) -> str:
            if row["state"] == SENT_BUT_CHUNK_OUTPUT_EMPTY:
                return "chunk_output_empty"
            kinds = {sig.get("kind") for sig in row.get("signals") or []}
            if "generic_citation_not_credited" in kinds:
                return "evidence_used_for_another_predicate"
            if "predicate_emitted_without_directed_evidence" in kinds:
                return "predicate_without_located_evidence"
            return "directive_unaddressed"

        gap_kinds = collections.Counter(kind_of(row) for row in pending)
        work.append({
            "document_id": report["document_id"], "profile_id": report["profile_id"],
            "chunk_id": report["chunk_id"], "first_pass_status": report["status"],
            "only_task_ids": [row["task_id"] for row in pending][:max_tasks_per_chunk],
            "task_count": len(pending),
            "gap_kinds": dict(gap_kinds),
            "expected_evidence": {row["task_id"]: row["located_element_ids"] for row in pending},
            "predicates": sorted({row.get("predicate") for row in pending if row.get("predicate")}),
            "why": ("chunk produced no output on the first pass" if report["output_empty"]
                    else "directive reached the request but no relation carries its predicate on the located "
                         "evidence and the task was not filed as unresolved"),
        })
    return work


def rollup(reports: list[dict]) -> dict:
    """Per-state totals, per-document task coverage, and the gap list a reviewer has to act on."""
    totals = collections.Counter()
    not_sent = collections.Counter()
    diagnostics = collections.Counter()
    explanation_keys = collections.Counter()
    missing_explanation_by_reason = collections.Counter()
    for report in reports:
        totals.update(report["counts"])
        diagnostics.update(report.get("diagnostics") or {})
        not_sent.update(report.get("not_sent_reasons") or {})
        totals["planned"] += report["planned_tasks"]
        totals["sent"] += report["sent_directives"]
        totals["chunks"] += 1
        totals["empty_chunks"] += 1 if report["output_empty"] else 0
        totals["evidence_free_findings"] += sum(n for kind, n in (report.get("finding_kinds") or {}).items()
                                                if kind != "ENDPOINT_WITHOUT_RECORD")
        totals["dangling_endpoints"] += (report.get("finding_kinds") or {}).get("ENDPOINT_WITHOUT_RECORD", 0)
        totals["unresolved_items"] += report["unresolved_shape"]["items"]
        totals["unresolved_missing_reason"] += len(report["unresolved_shape"]["missing_reason"])
        totals["unresolved_missing_explanation"] += len(report["unresolved_shape"]["missing_explanation"])
        missing_explanation_by_reason.update(report["unresolved_shape"].get("missing_explanation_by_reason") or {})
        totals["unresolved_canonical_details"] += report["unresolved_shape"]["canonical_details"]
        explanation_keys.update(report["unresolved_shape"]["explanation_keys"])
        totals["illegal_terminal_state"] += 0 if report["terminal_state"]["allowed"] else 1

    best = {}
    rank = {COVERED_IN_CHUNK_EVIDENCE: 0, COVERED_BY_OFF_CHUNK_EVIDENCE: 1, EXPLICIT_UNRESOLVED_WITH_REASON: 2,
            SENT_BUT_NOT_ADDRESSED: 3, SENT_BUT_CHUNK_OUTPUT_EMPTY: 4, NOT_SENT_TO_REQUEST: 5}
    source_units = cited_units = 0
    filed_reasons: collections.Counter = collections.Counter()
    for report in reports:
        for row in report["tasks"]:
            key = (report["document_id"], report["profile_id"], row["task_id"])
            if key not in best or rank[row["state"]] < rank[best[key]["state"]]:
                best[key] = dict(row, chunk=report["chunk"])
        coverage = report.get("unit_coverage") or {}
        source_units += coverage.get("source_units", 0)
        cited_units += coverage.get("cited_units", 0)
        filed_reasons.update(report.get("filed_reasons") or {})
    per_task = collections.Counter(row["state"] for row in best.values())
    return {
        "chunks": totals["chunks"], "empty_chunks": totals["empty_chunks"],
        "planned_task_chunk_pairs": totals["planned"], "directives_sent": totals["sent"],
        "state_totals": {state: totals.get(state, 0) for state in COVERAGE_STATES},
        "not_sent_reasons": {k: not_sent.get(k, 0) for k in NOT_SENT_REASONS},
        "document_level_unique_tasks": {"total": len(best),
                                        **{state: per_task.get(state, 0) for state in COVERAGE_STATES}},
        "diagnostics": dict(diagnostics, unresolved_items=totals["unresolved_items"],
                            unresolved_explanation_keys=dict(explanation_keys),
                            unresolved_canonical_details=totals["unresolved_canonical_details"],
                            unresolved_missing_explanation_by_reason=dict(missing_explanation_by_reason)),
        "unresolved_explanation_ownership": {
            "engine_written": missing_explanation_by_reason.get("ENDPOINT_TYPE_MISMATCH_DEMOTED", 0),
            "model_written": totals["unresolved_missing_explanation"]
                             - missing_explanation_by_reason.get("ENDPOINT_TYPE_MISMATCH_DEMOTED", 0),
            "by_reason": dict(missing_explanation_by_reason),
        },
        "red_lines": {
            "evidence_free_findings": totals["evidence_free_findings"],
            "dangling_relation_endpoints": totals["dangling_endpoints"],
            "unresolved_without_reason": totals["unresolved_missing_reason"],
            "unresolved_without_explanation": totals["unresolved_missing_explanation"],
            "terminal_states_outside_valid_failed": totals["illegal_terminal_state"],
        },
        "unique_task_coverage": (per_task.get(COVERED_IN_CHUNK_EVIDENCE, 0)
                                 + per_task.get(COVERED_BY_OFF_CHUNK_EVIDENCE, 0)) / max(len(best), 1),
        "source_unit_coverage": {"source_units": source_units, "cited_units": cited_units,
                                 "uncited_units": source_units - cited_units,
                                 "cited_ratio": round(cited_units / source_units, 4) if source_units else None},
        "filed_reason_totals": dict(filed_reasons.most_common()),
    }
