"""P5-AUTO-RECOVERY-001: turn the pilot's human-review bucket into an automatic recovery loop.

Terminal states for a chunk produced here are VALID and FAILED only. NEEDS_REVIEW survives as an
internal per-round signal that selects a recovery strategy; it is never a final state and never
written as a formal result. Historical P4 / S02.4b run directories are read, never rewritten, and this
module does not touch pilot_config.yaml, the frozen Schema v0.4 or the Validator's judgement standard.

What is deliberately reused instead of re-derived:
* the original `validate_payload` (unchanged) as the sole gate for VALID;
* the failed chunk's own `source_units` / `source_element_ids` from disk, so recovery re-asks exactly
  that chunk and never the whole document;
* the Document IR `source_anchor` records to repair anchor fields, so an anchor is repaired from the
  evidence index rather than invented;
* `build_messages` / `compile_profile_contract`, so the prompt and contract are the same request the
  failed chunk was built from.

The recovery rules below are the whole point of the module, so each one states what it must not do.
"""

from __future__ import annotations

import copy
import json
import re
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from pilot_llm_workflow import (CHUNK_STATUSES, ChatMessage, KNOWLEDGE_CHANNEL_VERSION, LLMOutputTruncated, PILOT_ROOT, PilotLLMClient,
                                anchor_index_from_ir, attach_sample_identity_channel,
                                build_endpoint_alias_index, build_knowledge_channels,
                                build_messages, build_profile_contexts, compact_evidence_report,
                                compact_relation_candidates, compile_profile_contract, filter_route_tasks_for_chunk,
                                knowledge_citation_ids, locate_document_evidence, measure_request,
                                normalize_source_anchors, read_json, sample_identity_channel_status,
                                schema_anchor_quote_field, validate_payload, write_json)

# ---------------------------------------------------------------- error taxonomy (validator codes)

# Each tuple is (error_class, validator code fragments). Matching is substring-based against the
# codes validate_payload actually emits, so a new validator code that is not listed here surfaces as
# an UNMAPPED_VALIDATOR_ERROR instead of being silently unrecoverable (see classify_errors).
ERROR_CLASS_RULES = (
    ("EVIDENCE_ANCHOR", ("_unknown_element_id", "_anchor_document_mismatch", "_anchor_missing_element_type",
                          "_anchor_invalid_element_type", "_missing_source_anchor", "_anchor_must_be_object")),
    ("RELATION_ENDPOINT", ("_unresolved_subject", "_unresolved_object", "_type_mismatch",
                           "_registry_only_predicate_not_document_fact")),
    ("SCHEMA_ENUM", ("_invalid_enum_value", "_invalid_mapping_status", "_invalid_information_status",
                     "_invalid_directionality", "_invalid_origin", "_unknown_record_type", "_unknown_predicate",
                     "_fields_not_in_schema", "_unmapped_candidate_missing_surface_form")),
    ("FIELD_TYPE", ("_must_be_string", "_must_be_number", "_must_be_integer", "_must_be_boolean",
                    "_must_be_array", "_must_be_object", "_fields_not_must_be_object", "_fields_must_be_object")),
    ("MISSING_FIELD", ("_missing_record_id", "_missing_document_id", "_missing_record_type",
                       "_missing_information_status", "_missing_origin", "_missing_source_anchors",
                       "_missing_provenance_schema_version", "_missing_relation_id", "_missing_subject_ref",
                       "_missing_predicate", "_missing_object_ref", "_missing_mapping_status",
                       "_missing_directionality", "_missing_qualifiers", "_missing_typed_field", "_missing_")),
    ("IDENTITY_SHAPE", ("document_id_mismatch", "profile_id_mismatch", "_document_mismatch", "duplicate_record_id",
                        "_provenance_schema_version_mismatch")),
    ("RECOVERY_COVERAGE", ("SUBTASKS_NOT_RECOVERED", "ALL_SUBTASKS_LOST", "NO_USABLE_MODEL_RESPONSE",
                           "RECOVERY_INPUT_UNAVAILABLE", "DOCUMENT_NOT_PREPROCESSED")),
)

# Exceptions that mean "the request never got an answer", not "the answer is wrong".
TRANSIENT_ERROR_TYPES = ("APIConnectionError", "APITimeoutError", "APIStatusError", "APIResponseValidationError",
                         "ConnectionError", "ConnectTimeout", "ReadTimeout", "RemoteProtocolError",
                         "AsyncAPIError", "InternalServerError")

STRATEGY_BY_CLASS = {
    # Six classes are derived from unchanged Validator codes.
    "IDENTITY_SHAPE": "deterministic_envelope_repair",
    "EVIDENCE_ANCHOR": "anchor_restore_from_ir",
    "SCHEMA_ENUM": "targeted_reask",
    "FIELD_TYPE": "targeted_reask",
    "MISSING_FIELD": "targeted_reask",
    "RELATION_ENDPOINT": "targeted_reask",
    # Two classes come from collect_findings, not the Validator: they buy one evidence-carrying re-ask
    # and can never be satisfied by the engine writing a value or a link itself.
    "NUMBER_UNIT_MISMATCH": "targeted_reask_with_ir_quote",
    "SAMPLE_CONDITION_LINK": "targeted_reask_with_endpoint_candidates",
    # Two classes come from the transport layer.
    "OUTPUT_TRUNCATED": "shrink_and_split",
    "API_CONNECTION": "bounded_retry_then_split",
    # Engine-emitted codes, not Validator codes: they say the recovery budget ran out, so they must not
    # be reported as an UNMAPPED_VALIDATOR_ERROR, which would read as an unknown schema rule.
    "RECOVERY_COVERAGE": "terminal_no_further_strategy",
}

# Advisory findings are not validator errors: they never flip VALID to FAILED, and they never let the
# engine fill a value in itself. They only buy one extra evidence-carrying re-ask.
NUMERIC_FIELD_PATTERN = re.compile(r"(value|shift|intensity|temperature|pressure|duration|area|content|loading|amount)$", re.I)
UNIT_FIELD_PATTERN = re.compile(r"(unit|basis)$", re.I)


def classify_errors(errors: list[str]) -> dict[str, list[str]]:
    """Bucket validator codes into recovery classes; unmapped codes stay visible."""
    buckets: dict[str, list[str]] = {}
    for error in errors:
        if not isinstance(error, str):
            buckets.setdefault("UNMAPPED_VALIDATOR_ERROR", []).append(str(error))
            continue
        for error_class, fragments in ERROR_CLASS_RULES:
            if any(fragment in error for fragment in fragments):
                buckets.setdefault(error_class, []).append(error)
                break
        else:
            buckets.setdefault("UNMAPPED_VALIDATOR_ERROR", []).append(error)
    return buckets


# ---------------------------------------------------------------- deterministic repairs (no LLM call)

def repair_envelope(payload: dict, doc_id: str, profile: str, schema_version: str) -> list[str]:
    """Rebuild container identity fields the runner already knows.

    Only fields whose correct value is determined by the run context (document id, profile id, the
    Schema version we asked the model to echo) may be filled here, and only by replacing a wrong or
    absent value with that known value. No scientific field is ever written.
    """
    repairs: list[str] = []
    if payload.get("document_id") != doc_id:
        payload["document_id"] = doc_id
        repairs.append("envelope.document_id")
    if payload.get("profile_id") != profile:
        payload["profile_id"] = profile
        repairs.append("envelope.profile_id")
    for section in ("records", "relations", "unresolved", "warnings"):
        if not isinstance(payload.get(section), list):
            payload[section] = []
            repairs.append(f"envelope.{section}_reset_to_empty_array")
    for index, record in enumerate(payload["records"]):
        if not isinstance(record, dict):
            continue
        if record.get("document_id") != doc_id:
            record["document_id"] = doc_id
            repairs.append(f"record[{index}].document_id")
        provenance = record.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {} if provenance is None else {"note": "provenance_replaced"}
            record["provenance"] = provenance
        if not provenance.get("schema_version"):
            provenance["schema_version"] = schema_version
            repairs.append(f"record[{index}].provenance.schema_version")
        elif provenance.get("schema_version") != schema_version:
            provenance["schema_version"] = schema_version
            repairs.append(f"record[{index}].provenance.schema_version_overridden")
        if not isinstance(record.get("source_anchors"), list):
            record["source_anchors"] = []
            repairs.append(f"record[{index}].source_anchors_reset")
    for index, relation in enumerate(payload["relations"]):
        if not isinstance(relation, dict):
            continue
        if relation.get("document_id") != doc_id:
            relation["document_id"] = doc_id
            repairs.append(f"relation[{index}].document_id")
        if not isinstance(relation.get("source_anchors"), list):
            relation["source_anchors"] = []
            repairs.append(f"relation[{index}].source_anchors_reset")
        if not isinstance(relation.get("qualifiers"), dict):
            relation["qualifiers"] = {}
            repairs.append(f"relation[{index}].qualifiers_reset")
    return repairs


def restore_anchors(payload: dict, anchor_index: dict[str, dict], allowed_element_ids: set[str],
                    quote_field: str | None = None) -> list[str]:
    """Repair anchor element_id / element_type / page / locator from the Document IR, never from the model's say-so.

    U9a: the rule now lives once, in `pilot_llm_workflow.normalize_source_anchors`, and the first-extraction
    stage calls the same function. Keeping a recovery-only copy is how the two stages ended up writing
    different anchor shapes for the same kind of citation.
    """
    return normalize_source_anchors(payload, anchor_index, allowed_element_ids, quote_field=quote_field)


# ---------------------------------------------------------------- advisory findings (evidence-carrying re-ask)

SAMPLE_LINK_PREDICATES = frozenset({"ABOUT_SAMPLE", "HAS_SAMPLE", "MEASURES", "HAS_FEATURE"})
UNLINKED_RECORD_TYPES = frozenset({"Measurement", "PerformanceTest", "CharacterizationProcess", "PeakSignal"})


def collect_findings(payload: dict) -> list[dict]:
    """Structural value/unit and sample-link findings, reported but never used to fabricate a fill.

    Every field the model wrote is inspected only when it is a string: a `predicate` returned as an object
    must not raise inside the advisory layer, because that aborts the whole chunk after a paid-for call.
    """
    findings: list[dict] = []

    def text(container: dict, key: str) -> str | None:
        value = container.get(key)
        return value if isinstance(value, str) else None

    record_ids = {rid for rid in (text(row, "record_id") for row in payload.get("records", [])
                                  if isinstance(row, dict)) if rid}
    linked = {text(row, "subject_ref") for row in payload.get("relations", [])
              if isinstance(row, dict) and text(row, "predicate") in SAMPLE_LINK_PREDICATES}
    for index, record in enumerate(payload.get("records", [])):
        if not isinstance(record, dict):
            continue
        fields = record.get("fields")
        record_id = text(record, "record_id")
        if isinstance(fields, dict):
            numeric = [name for name in fields if isinstance(name, str) and NUMERIC_FIELD_PATTERN.search(name)
                       and isinstance(fields[name], (int, float, str)) and fields[name] not in (None, "", "null")]
            has_unit = any(isinstance(name, str) and UNIT_FIELD_PATTERN.search(name) and fields[name] for name in fields)
            if numeric and not has_unit:
                findings.append({"kind": "VALUE_WITHOUT_UNIT", "target": f"record[{index}]", "record_id": record_id,
                                 "fields": sorted(numeric)[:6]})
        if text(record, "record_type") in UNLINKED_RECORD_TYPES \
                and record_id is not None and record_id not in linked:
            findings.append({"kind": "UNLINKED_SAMPLE_OR_CONDITION", "target": f"record[{index}]", "record_id": record_id,
                             "record_type": text(record, "record_type"), "candidate_records": len(record_ids)})
    return findings


# ---------------------------------------------------------------- targeted re-ask

def offending_subset(payload: dict, errors: list[str], schema: dict, doc_id: str, profile: str,
                     allowed_element_ids: set[str]) -> dict:
    """Ask about only the objects that failed, with the exact allowed values from the frozen Schema.

    The Schema is read, never widened: the allowed lists handed to the model are the ones the
    Validator will still enforce.
    """
    record_indexes, relation_indexes = set(), set()
    for error in errors:
        match = re.match(r"(record|relation)\[(\d+)\]", str(error))
        if match:
            (record_indexes if match.group(1) == "record" else relation_indexes).add(int(match.group(2)))
    enums = schema.get("enums", {})
    predicate_specs = {row.get("id"): row for row in schema.get("canonical_predicates", []) if isinstance(row, dict)}
    document_predicates = sorted(pid for pid, spec in predicate_specs.items() if spec.get("layer") == "document_instance")
    subset = {
        "record_type_candidates_for_profile": schema.get("_profile_record_types", {}).get(profile, []),
        "allowed_record_ids": sorted(rid for rid in (record.get("record_id") for record in payload.get("records", []) if isinstance(record, dict)) if isinstance(rid, str)),
        "document_instance_predicates": document_predicates,
        "predicate_domain_range": {pid: {"domain": str(spec.get("domain")), "range": str(spec.get("range"))}
                                   for pid, spec in sorted(predicate_specs.items()) if spec.get("layer") == "document_instance"},
        "enums": {name: enums.get(name, []) for name in ("MappingStatus", "InformationStatus", "Origin", "RecordOrigin") if name in enums},
        "relation_enum_fields": {name: schema.get("relation_record", {}).get("fields", {}).get(name, {}).get("values", [])
                                 for name in ("mapping_status", "directionality")},
        "anchor_element_ids_in_this_chunk": sorted(allowed_element_ids),
        "anchor_element_types": schema.get("source_anchor", {}).get("fields", {}).get("element_type", {}).get("values", []),
        "records": [payload["records"][i] for i in sorted(record_indexes) if i < len(payload.get("records", []))],
        "relations": [payload["relations"][i] for i in sorted(relation_indexes) if i < len(payload.get("relations", []))],
    }
    return subset


def endpoint_constraint_lines(errors: list[str], subset: dict) -> list[str]:
    """Restate the frozen domain/range next to each mismatch instead of leaving it buried in the context blob.

    Live evidence: a sub-task burned two repair rounds on the same `relation[0]_domain_type_mismatch:
    CharacterizationProcess:PREPARED_BY` while the allowed types were only reachable as one key among many
    in the correction-context JSON. Showing the constraint beside the error does not change the constraint.
    """
    ranges = subset.get("predicate_domain_range", {})
    lines, seen = [], set()
    for error in errors:
        match = re.match(r"relation\[\d+\]_(domain|range)_type_mismatch:([^:]+):(.+)$", str(error))
        if not match:
            continue
        kind, actual, predicate = match.groups()
        if (kind, predicate) in seen:
            continue
        seen.add((kind, predicate))
        spec = ranges.get(predicate)
        if not spec:
            continue
        other = "range" if kind == "domain" else "domain"
        lines.append(f"{predicate}: {kind} must be one of {spec[kind]} (you used {actual}); "
                     f"the {other} must be one of {spec[other]}.")
    return lines


def repair_instructions(errors: list[str], subset: dict, findings: list[dict]) -> str:
    lines = [
        "REPAIR ROUND. The previous answer failed the unchanged structural Validator.",
        "Return the same JSON shape, containing ONLY the objects listed below, corrected.",
        "Do not change any reported value, unit, surface form or scientific claim to make a check pass.",
        "Do not silently drop a record or relation. For each offending object do exactly one of: "
        "(a) re-point it at an existing record whose record_type already satisfies the predicate, "
        "(b) choose an allowed predicate whose domain and range match the two endpoints you cited, or "
        "(c) move the statement into the `unresolved` array with its claim text, the two endpoint descriptions "
        "and one allowed element id, so the gap stays recorded instead of becoming a fabricated relation.",
        "Use only the allowed enum values and document_instance predicates given below. The Schema is not relaxed.",
        f"VALIDATOR ERRORS:\n{json.dumps(errors[:40], ensure_ascii=False)}",
    ]
    constraints = endpoint_constraint_lines(errors, subset)
    if constraints:
        lines.append("ENDPOINT TYPE RULES FROM THE FROZEN SCHEMA:\n" + "\n".join(constraints))
    if findings:
        lines.append(f"EVIDENCE FINDINGS TO RESOLVE (add the missing unit or the sample/condition link from the cited text; never invent it):\n{json.dumps(findings[:20], ensure_ascii=False)}")
    lines.append(f"CORRECTION CONTEXT:\n{json.dumps(subset, ensure_ascii=False)}")
    return "\n".join(lines)


def merge_payloads(payloads: list[dict], doc_id: str, profile: str) -> dict:
    """Join sub-task results into one chunk payload with namespaced ids, preserving every record.

    Nothing is deduplicated away: a namespace collision is resolved by prefixing, and every relation
    endpoint is rewritten to the namespaced id so local resolution still holds.
    """
    merged = {"document_id": doc_id, "profile_id": profile, "records": [], "relations": [], "unresolved": [], "warnings": []}
    for slot, payload in enumerate(payloads):
        if not isinstance(payload, dict):
            continue
        rename = {}
        for record in payload.get("records", []) if isinstance(payload.get("records"), list) else []:
            if not isinstance(record, dict):
                continue
            original = record.get("record_id")
            namespaced = f"S{slot}_{original}" if isinstance(original, str) and original else f"S{slot}_R{len(merged['records']) + 1}"
            if isinstance(original, str):
                rename[original] = namespaced
            record["record_id"] = namespaced
            merged["records"].append(record)
        for relation in payload.get("relations", []) if isinstance(payload.get("relations"), list) else []:
            if not isinstance(relation, dict):
                continue
            relation["relation_id"] = f"S{slot}_{relation.get('relation_id') or len(merged['relations']) + 1}"
            for key in ("subject_ref", "object_ref"):
                value = relation.get(key)
                if isinstance(value, str) and value in rename:
                    relation[key] = rename[value]
            merged["relations"].append(relation)
        for key in ("unresolved", "warnings"):
            value = payload.get(key)
            if isinstance(value, list):
                merged[key].extend(value)
    return merged


def gap_key(row) -> str | None:
    """Identity of an `unresolved`/`warnings` row, whichever spelling of the relation id was used.

    Live trial 9 filed the same gap twice because the model writes `original_relation_id` and the engine writes
    `relation_id`; without one shared key the repair merge cannot see the row it should replace.
    """
    if not isinstance(row, dict):
        return None
    for name in ("relation_id", "original_relation_id", "record_id"):
        value = row.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def apply_repair(previous: dict, repaired: dict) -> tuple[dict, list[str]]:
    """Fold a repair-round answer into the payload it was correcting; never let it shrink that payload.

    The repair prompt asks for ONLY the offending objects, so adopting the answer wholesale would delete every
    record the model had already got right and then validate the smaller payload clean. Live trial 5 did exactly
    that and reported VALID on 5 records where round 2 had 16. Anything the re-ask did not return is kept as it
    was, so an object that was not fixed keeps the chunk honestly FAILED instead of vanishing.
    """
    merged = copy.deepcopy(previous)
    notes: list[str] = []
    for section, id_field in (("records", "record_id"), ("relations", "relation_id")):
        rows = merged.get(section) if isinstance(merged.get(section), list) else []
        position = {row.get(id_field): index for index, row in enumerate(rows)
                    if isinstance(row, dict) and isinstance(row.get(id_field), str)}
        incoming = repaired.get(section) if isinstance(repaired.get(section), list) else []
        for row in incoming:
            if not isinstance(row, dict):
                rows.append(copy.deepcopy(row))
                notes.append(f"{section}_appended_non_object")
                continue
            identifier = row.get(id_field)
            if isinstance(identifier, str) and identifier in position:
                rows[position[identifier]] = copy.deepcopy(row)
            else:
                position[identifier] = len(rows)
                rows.append(copy.deepcopy(row))
                notes.append(f"{section}_appended:{identifier if isinstance(identifier, str) else 'anon'}")
        merged[section] = rows
    for section in ("unresolved", "warnings"):
        existing = merged.get(section) if isinstance(merged.get(section), list) else []
        incoming = repaired.get(section) if isinstance(repaired.get(section), list) else []
        rows = copy.deepcopy(existing)
        for row in copy.deepcopy(incoming):
            identifier = gap_key(row)
            position = next((index for index, held in enumerate(rows) if isinstance(held, dict)
                             and identifier is not None and gap_key(held) == identifier), None)
            if position is None:
                rows.append(row)
            else:
                rows[position] = row
                notes.append(f"{section}_replaced:{identifier}")
        merged[section] = rows
        if incoming:
            notes.append(f"{section}_extended_by_{len(incoming)}")
    return merged, notes


# ---------------------------------------------------------------- chunk recovery driver

class RecoveryClient:
    """Thin wrapper that counts calls, tokens and seconds per chunk and never logs the credential."""

    def __init__(self, service: PilotLLMClient, ledger: dict):
        self.service = service
        self.ledger = ledger

    def call(self, messages, tag: str) -> tuple[dict | None, dict]:
        attempt = {"tag": tag, "started_at": datetime.now(timezone.utc).isoformat()}
        started = time.perf_counter()
        attempt["request_total_chars"] = sum(len(message.content) for message in messages)
        try:
            response = self.service.chat(messages, response_format={"type": "json_object"})
            attempt["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            usage = response.usage or {}
            attempt.update({"finish_reason": response.finish_reason, "prompt_tokens": usage.get("prompt_tokens"),
                            "completion_tokens": usage.get("completion_tokens"), "error_type": None})
            self.ledger["calls"] += 1
            self.ledger["prompt_tokens"] += usage.get("prompt_tokens") or 0
            self.ledger["completion_tokens"] += usage.get("completion_tokens") or 0
            self.ledger["transient_failures"] = self.ledger.get("transient_failures", 0)
            try:
                data = json.loads(response.content)
            except (json.JSONDecodeError, TypeError) as exc:
                attempt["error_type"] = f"UNPARSEABLE_JSON:{type(exc).__name__}"
                self.ledger["parse_failures"] = self.ledger.get("parse_failures", 0) + 1
                return None, attempt
            if not isinstance(data, dict):
                attempt["error_type"] = f"NON_OBJECT_JSON:{type(data).__name__}"
                self.ledger["parse_failures"] = self.ledger.get("parse_failures", 0) + 1
                return None, attempt
            return data, attempt
        except LLMOutputTruncated as exc:
            attempt["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            attempt["error_type"] = "LLMOutputTruncated"
            self.ledger["calls"] += 1
            self.ledger["truncations"] = self.ledger.get("truncations", 0) + 1
            return None, attempt
        except Exception as exc:  # noqa: BLE001 - never echo request secrets into the ledger
            attempt["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            attempt["error_type"] = type(exc).__name__
            self.ledger["calls"] += 1
            if attempt["error_type"] in TRANSIENT_ERROR_TYPES:
                self.ledger["transient_failures"] = self.ledger.get("transient_failures", 0) + 1
            return None, attempt


def recover_unit_group(client: RecoveryClient, doc: dict, profile: str, units: list[dict], tasks: list[dict],
                       relations: list[dict], schema: dict, prompt_contract: dict, schema_version: str,
                       budget: dict, depth: int = 0) -> dict:
    """Recover one group of source units. Returns a chunk-level outcome with VALID or FAILED only."""
    allowed_element_ids = {unit["element_id"] for unit in units if isinstance(unit, dict) and unit.get("element_id")}
    anchor_index = budget["anchor_index"]
    # Channels are rebuilt per group, not carried down: a split sub-task must be asked about the directives whose
    # evidence touches its own elements, and its snippet flags must describe what is actually in its request.
    knowledge = budget.get("knowledge")
    channels = (build_knowledge_channels(knowledge["task_rows"], knowledge["evidence"], allowed_element_ids,
                                         anchor_index)
                if knowledge else None) or {}
    # Same reason as the directives: a split sub-group is asked about the samples its own units can name.
    attach_sample_identity_channel(channels, doc["document_id"], allowed_element_ids)
    citable_element_ids = knowledge_citation_ids(allowed_element_ids, channels)
    messages = build_messages(doc, profile, tasks, units, relations, schema_version, prompt_contract, channels)
    base_messages = messages
    payload = None
    attempts = []
    rounds = []
    consecutive_transport_failures = 0
    awaiting_repair = False

    for round_index in range(1, budget["max_rounds"] + 1):
        if client.ledger["calls"] >= budget["max_calls_per_chunk"]:
            rounds.append({"round": round_index, "action": "CALL_CAP_REACHED", "calls_used": client.ledger["calls"]})
            break
        if budget.get("stop_after_seconds") and time.perf_counter() - budget["started_at"] > budget["stop_after_seconds"]:
            rounds.append({"round": round_index, "action": "WALL_CAP_REACHED",
                           "seconds_used": round(time.perf_counter() - budget["started_at"], 1)})
            break
        data, attempt = client.call(base_messages, f"round{round_index}")
        attempts.append(attempt)
        if data is None:
            error_class = "OUTPUT_TRUNCATED" if attempt.get("error_type") == "LLMOutputTruncated" else (
                "API_CONNECTION" if attempt.get("error_type") in TRANSIENT_ERROR_TYPES else "UNPARSEABLE_JSON")
            rounds.append({"round": round_index, "action": "CALL_FAILED", "error_class": error_class,
                           "error_type": attempt.get("error_type"), "seconds": round((attempt.get("elapsed_ms") or 0) / 1000, 1)})
            if error_class in {"OUTPUT_TRUNCATED", "API_CONNECTION"}:
                consecutive_transport_failures += 1
                # The ~60 s severance and truncations both mean "this request is too big to finish",
                # so the response is to split the group, not to hammer the same request again.
                if consecutive_transport_failures >= budget["max_consecutive_transport_failures"] and depth < budget["max_depth"]:
                    return {"outcome": "SPLIT_REQUIRED", "units": units, "attempts": attempts, "rounds": rounds}
            continue
        consecutive_transport_failures = 0
        if awaiting_repair and isinstance(payload, dict):
            previous_counts = (len(payload.get("records", [])), len(payload.get("relations", [])))
            payload, repair_notes = apply_repair(payload, data)
        else:
            payload, repair_notes, previous_counts = data, [], None
        repairs = repair_envelope(payload, doc["document_id"], profile, schema_version)
        repairs += restore_anchors(payload, anchor_index, citable_element_ids,
                                   quote_field=schema_anchor_quote_field(schema))
        errors = validate_payload(payload, citable_element_ids, doc["document_id"], profile, schema)
        findings = collect_findings(payload)
        rounds.append({"round": round_index, "action": "VALIDATED", "errors_before": len(errors),
                       "validator_errors": errors[:12],
                       "deterministic_repairs": repairs, "error_classes": {k: len(v) for k, v in classify_errors(errors).items()},
                       "advisory_findings": len(findings), "records": len(payload.get("records", [])),
                       "relations": len(payload.get("relations", [])),
                       "repair_objects_returned": sum(len(data.get(key) or []) for key in ("records", "relations")
                                                      if isinstance(data.get(key), list)) if awaiting_repair else 0,
                       "repair_merge": repair_notes[:8],
                       "carried_over_from_previous_round": previous_counts})
        if not errors:
            return {"outcome": "OK", "payload": payload, "attempts": attempts, "rounds": rounds, "findings": findings,
                    "channel_stats": channels.get("channel_stats") if channels else None,
                    "sample_identity_channel": channels.get("sample_identity_channel", {})}
        if round_index >= budget["max_rounds"]:
            break
        subset = offending_subset(payload, errors, schema, doc["document_id"], profile, citable_element_ids)
        extra = ChatMessage(role="user", content=repair_instructions(errors, subset, findings if round_index == 1 else []))
        base_messages = messages + [extra]
        awaiting_repair = True

    errors = validate_payload(payload, citable_element_ids, doc["document_id"], profile, schema) if payload else ["NO_USABLE_MODEL_RESPONSE"]
    demotions = demote_invalid_relations(payload, errors) if payload and errors else []
    if demotions:
        errors = validate_payload(payload, citable_element_ids, doc["document_id"], profile, schema)
    if payload:
        rounds.append({"round": budget["max_rounds"], "action": "DEMOTED_INVALID_RELATIONS",
                       "count": len(demotions), "relation_ids": [row["relation_id"] for row in demotions],
                       "demotions": demotions, "errors_after": len(errors)})
    return {"outcome": "FAILED" if payload is None or errors else "OK", "payload": payload, "attempts": attempts,
            "rounds": rounds, "errors": errors, "demotions": demotions,
            "channel_stats": channels.get("channel_stats") if channels else None,
            "sample_identity_channel": channels.get("sample_identity_channel", {}),
            "findings": collect_findings(payload) if payload else []}


def demote_invalid_relations(payload: dict, errors: list[str]) -> list[dict]:
    """Move relations the frozen Schema rejects on endpoint type into `unresolved`, verbatim.

    An endpoint mismatch is not a formatting slip the model can patch on request: the sentence is real source
    content but the edge is illegal, so re-asking either loops forever or invites the model to delete scientific
    information. The Schema's own gap channel keeps the statement with its anchors and makes the chunk pass the
    unchanged strict Validator without asserting an illegal relation.
    """
    relations = payload.get("relations")
    if not isinstance(relations, list):
        return []
    records = {row.get("record_id"): row for row in payload.get("records", []) if isinstance(row, dict)}
    unresolved = payload.get("unresolved")
    if not isinstance(unresolved, list):
        unresolved = []
        payload["unresolved"] = unresolved
    targets = {int(match.group(1)) for error in errors
               if (match := re.match(r"^relation\[(\d+)\]_(?:domain|range)_type_mismatch:", str(error)))}
    demoted = []
    for position in sorted(targets):
        relation = relations[position] if position < len(relations) else None
        if not isinstance(relation, dict):
            continue
        identifier = relation.get("relation_id")
        subject_type = (records.get(relation.get("subject_ref")) or {}).get("record_type")
        object_type = (records.get(relation.get("object_ref")) or {}).get("record_type")
        entry = {"reason": "ENDPOINT_TYPE_MISMATCH_DEMOTED",
                 "relation_id": identifier,
                 "predicate": relation.get("predicate"),
                 "subject_type": subject_type,
                 "object_type": object_type,
                 "details": f"The source sentence was kept, but the Schema forbids this edge: "
                            f"{subject_type} -[{relation.get('predicate')}]-> {object_type} is not an allowed "
                            f"domain/range for that predicate, so the relation was demoted to unresolved instead "
                            f"of asserted. The statement is recoverable by adding a record type the Schema declares "
                            f"for these endpoints, not by editing the quote.",
                 "relation": copy.deepcopy(relation)}
        anchors = relation.get("source_anchors")
        if isinstance(anchors, list) and isinstance(anchors[0], dict) and isinstance(anchors[0].get("source_quote"), str):
            entry["claim_text"] = anchors[0]["source_quote"]
        filed = next((row for row in unresolved if identifier is not None and gap_key(row) == identifier), None)
        if filed is None:
            unresolved.append(entry)
        else:
            filed["relation"] = entry["relation"]
            filed["reason"] = entry["reason"]
            if not any(str(filed.get(key) or "").strip() for key in ("details", "detail", "note", "message", "claim_text")):
                filed["details"] = entry["details"]
        demoted.append({"relation_id": identifier, "predicate": relation.get("predicate"),
                        "endpoints": [entry["subject_type"], entry["object_type"]],
                        "merged_into_existing_unresolved": filed is not None})
    for position in sorted(targets, reverse=True):
        if position < len(relations) and isinstance(relations[position], dict):
            relations.pop(position)
    return demoted


def split_units(units: list[dict], max_chars: int) -> list[list[dict]]:
    groups: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for unit in units:
        length = len(json.dumps(unit, ensure_ascii=False))
        if current and size + length > max_chars:
            groups.append(current)
            current, size = [], 0
        current.append(unit)
        size += length
    if current:
        groups.append(current)
    return groups


def leaf_reason(result: dict) -> str:
    """Why a leaf group did not recover, from the rounds that were actually attempted."""
    rounds = result.get("rounds") or []
    transport = sorted({row.get("error_type") or "unknown" for row in rounds if row.get("action") == "CALL_FAILED"})
    validator_errors = next((row.get("validator_errors") for row in reversed(rounds) if row.get("validator_errors")), [])
    # A leaf can be cut off before it ever fails on the wire or on a rule, so the cap that stopped it is itself
    # the reason: trial 8 lost three leaves with zero calls each to the chunk wall clock.
    caps = sorted({row.get("action") for row in rounds if row.get("action") in {"CALL_CAP_REACHED", "WALL_CAP_REACHED"}})
    parts = []
    if result.get("outcome") == "SPLIT_REQUIRED":
        parts.append("split_required")
    if transport:
        parts.append("transport:" + ",".join(transport))
    if validator_errors:
        parts.append("validator:" + ",".join(validator_errors[:3]))
    if caps:
        parts.append("budget:" + ",".join(caps))
    return " | ".join(parts) or str(result.get("outcome"))


def recover_chunk(cfg: dict, service: PilotLLMClient, doc: dict, profile: str, units: list[dict], tasks: list[dict],
                  relations: list[dict], schema: dict, prompt_contract: dict, anchor_index: dict, params: dict,
                  knowledge: dict | None = None) -> dict:
    """Recover exactly one historical chunk, splitting its own units if a single request cannot finish."""
    schema_version = schema["schema_metadata"]["version"]
    ledger = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "truncations": 0, "transient_failures": 0,
              "parse_failures": 0, "splits": 0}
    started = time.perf_counter()
    budget = {"max_rounds": params["max_rounds"], "max_calls_per_chunk": params["max_calls_per_chunk"],
              "max_consecutive_transport_failures": params["max_consecutive_transport_failures"],
              "max_depth": params["max_depth"], "anchor_index": anchor_index, "started_at": started,
              "stop_after_seconds": params.get("stop_after_seconds"), "knowledge": knowledge}
    chunk_units = {unit["element_id"] for unit in units if isinstance(unit, dict) and unit.get("element_id")}
    chunk_channels = (build_knowledge_channels(knowledge["task_rows"], knowledge["evidence"], chunk_units, anchor_index)
                      if knowledge else None) or {}
    attach_sample_identity_channel(chunk_channels, doc["document_id"], chunk_units)

    def drive(group: list[dict], depth: int) -> tuple[dict | None, bool, list[dict], list[dict], list[dict], list[dict]]:
        group_ids = sorted(unit["element_id"] for unit in group if unit.get("element_id"))
        group_tasks = filter_route_tasks_for_chunk(tasks, set(group_ids))
        group_relations = compact_relation_candidates(relations, set(group_ids))
        client = RecoveryClient(service, ledger)
        result = recover_unit_group(client, doc, profile, group, group_tasks, group_relations, schema,
                                   prompt_contract, schema_version, budget, depth)
        if result["outcome"] == "SPLIT_REQUIRED" and depth < params["max_depth"]:
            ledger["splits"] += 1
            # A fixed size cannot shrink a group that already fits it, so each level halves the budget:
            # the point of splitting is to shorten the generation, not just the input.
            size = max(params.get("min_subtask_context_chars", 0), params["subtask_max_context_chars"] // (2 ** depth))
            children = split_units(group, size)
            if len(children) < 2:
                return (result.get("payload"), False, result["attempts"], result["rounds"] + [
                    {"depth": depth, "action": "SPLIT_NO_PROGRESS", "subtask_context_chars": size,
                     "unit_count": len(group_ids)}],
                    result.get("findings", []),
                    [{"recovered": False, "units": group_ids, "depth": depth, "reason": leaf_reason(result)}])
            payloads, attempts, rounds, findings, leaves = [], [], [], [], []
            for child in children:
                payload, recovered, child_attempts, child_rounds, child_findings, child_leaves = drive(child, depth + 1)
                attempts.extend(child_attempts)
                rounds.extend([{**row, "depth": row.get("depth", depth + 1)} for row in child_rounds])
                findings.extend(child_findings)
                leaves.extend(child_leaves)
                if payload is not None and recovered:
                    payloads.append(payload)
            allowed = knowledge_citation_ids(chunk_units, chunk_channels)
            if not payloads:
                merged, merged_errors = None, ["ALL_SUBTASKS_LOST"]
            else:
                merged = merge_payloads(payloads, doc["document_id"], profile)
                merged_errors = validate_payload(merged, allowed, doc["document_id"], profile, schema)
            rounds.append({"depth": depth, "action": "MERGED_VALIDATION", "errors": len(merged_errors),
                           "validator_errors": merged_errors[:12], "subtasks": len(children),
                           "subtask_context_chars": size,
                           "subtasks_recovered": sum(1 for leaf in leaves if leaf["recovered"])})
            if merged_errors:
                findings.append({"kind": "MERGE_LEFT_ERRORS", "errors": merged_errors[:20]})
            return (merged, not merged_errors and all(leaf["recovered"] for leaf in leaves), attempts, rounds,
                    findings, leaves)
        return (result.get("payload"), result["outcome"] == "OK", result["attempts"], result["rounds"],
                result.get("findings", []),
                [{"recovered": result["outcome"] == "OK", "units": group_ids, "depth": depth,
                  "records": len(((result.get("payload") or {}).get("records")) or []),
                  "directives": (result.get("channel_stats") or {}).get("directives"),
                  "snippets": (result.get("channel_stats") or {}).get("snippets"),
                  "reason": None if result["outcome"] == "OK" else leaf_reason(result)}])

    payload, _recovered, attempts, rounds, findings, leaves = drive(units, 0)
    allowed = knowledge_citation_ids(chunk_units, chunk_channels)
    errors = validate_payload(payload, allowed, doc["document_id"], profile, schema) if payload else ["NO_USABLE_MODEL_RESPONSE"]
    status = "VALID" if payload and not errors else "FAILED"
    lost = [leaf for leaf in leaves if not leaf["recovered"]]
    empty = [leaf for leaf in leaves if leaf["recovered"] and not leaf.get("records")]
    coverage = {"total": len(leaves), "recovered": len(leaves) - len(lost), "empty": len(empty),
                "leaf_directives": [leaf.get("directives") for leaf in leaves],
                "lost": [{"units": leaf["units"][:6], "unit_count": len(leaf["units"]), "depth": leaf["depth"],
                          "reason": leaf["reason"]} for leaf in lost]}
    if empty:
        # A leaf that validates while contributing nothing is a coverage hole, not a pass: the units it owned
        # produced no record, so the chunk can be VALID and still be missing those paragraphs.
        findings = findings + [{"kind": "EMPTY_SUBTASK_RESULT", "leaves": len(empty),
                                "units": [row["units"][:4] for row in empty][:8]}]
    if coverage["total"] > 1 and lost:
        # The strict Validator can only judge the records that survived, so completeness has to be
        # gated here: merging three of five sub-tasks is a failed chunk, not a passing one.
        if status == "VALID":
            errors = [f"SUBTASKS_NOT_RECOVERED:{coverage['recovered']}of{coverage['total']}"]
        status = "FAILED"
    return {
        "document_id": doc["document_id"], "profile_id": profile, "status": status,
        "terminal_states_allowed": ["VALID", "FAILED"],
        "subtask_coverage": coverage,
        "source_element_ids": sorted(chunk_units),
        "citable_element_ids": sorted(allowed),
        "units": len(units),
        "knowledge_channels": chunk_channels if knowledge else None,
        "knowledge_channel_stats": (chunk_channels.get("channel_stats") if knowledge else None),
        "sample_identity_channel": chunk_channels.get("sample_identity_channel", {}),
        "recovery_rounds": len([row for row in rounds if row.get("action") in {"VALIDATED", "CALL_FAILED", "CALL_CAP_REACHED", "WALL_CAP_REACHED"}]),
        "llm_calls": ledger["calls"], "truncations": ledger["truncations"], "transient_failures": ledger["transient_failures"],
        "parse_failures": ledger["parse_failures"], "splits": ledger["splits"],
        "prompt_tokens": ledger["prompt_tokens"], "completion_tokens": ledger["completion_tokens"],
        "wall_seconds": round(time.perf_counter() - started, 1),
        "records": len(payload.get("records", [])) if payload else 0,
        "relations": len(payload.get("relations", [])) if payload else 0,
        "unresolved": len(payload.get("unresolved", [])) if payload else 0,
        "demoted_relations": sum(row.get("count", 0) for row in rounds if row.get("action") == "DEMOTED_INVALID_RELATIONS"),
        "subtasks_empty": coverage.get("empty", 0),
        "validator_errors": errors if status == "FAILED" else [],
        "error_classes": {key: len(value) for key, value in classify_errors(errors).items()} if status == "FAILED" else {},
        "advisory_findings": findings,
        "attempt_log": [{"tag": a.get("tag"), "seconds": round((a.get("elapsed_ms") or 0) / 1000, 1),
                         "error_type": a.get("error_type"), "finish_reason": a.get("finish_reason"),
                         "request_total_chars": a.get("request_total_chars"),
                         "completion_tokens": a.get("completion_tokens")} for a in attempts],
        "round_log": rounds,
        "payload": payload,
        "request_metrics": measure_request(build_messages(doc, profile, tasks, units, relations, schema_version,
                                                          prompt_contract, chunk_channels),
                                           cfg["llm"].get("max_context_chars_per_call", 14000)),
    }


RECOVERABLE_STATUSES = ("LLM_CALL_FAILED", "NEEDS_REVIEW", "NOT_RUN")


def resolve_run_root(original_run: str, output_dir: str | None = None) -> Path:
    """Locate an extraction run directory, whether the caller names a path or only a run id.

    Returning nothing used to be indistinguishable from "there were no failures", so an unresolvable run is
    an error here rather than an empty list. `output_dir` matters because a unit's run lives in that unit's
    tree (`output_s026/llm_extractions/...`), not only in the default `output/` tree.
    """
    raw = Path(original_run)
    if raw.is_absolute() and raw.is_dir():
        return raw
    candidates = []
    if output_dir:
        candidates.append(PILOT_ROOT / output_dir / "llm_extractions" / original_run)
    candidates += [PILOT_ROOT / original_run, PILOT_ROOT / "output" / "llm_extractions" / original_run]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError("no LLM run directory for " + repr(original_run) + "; tried "
                            + ", ".join(str(path.relative_to(PILOT_ROOT)) for path in candidates))


def load_failed_chunks(original_run: str, document_filter: str | None = None,
                       statuses: tuple[str, ...] = ("LLM_CALL_FAILED",),
                       output_dir: str | None = None) -> list[dict]:
    """Read the historical chunks a recovery pass should take over, reusing their own unit sets."""
    requested = tuple(statuses)
    if "VALID" in requested:
        raise ValueError("VALID chunks are terminal and must never be handed to recovery")
    unknown = sorted(set(requested) - set(CHUNK_STATUSES) - {"FAILED"})
    if unknown:
        raise ValueError(f"unknown chunk statuses: {unknown}; known: {list(CHUNK_STATUSES)}")
    run_root = resolve_run_root(original_run, output_dir)
    wanted = {item.strip() for item in str(document_filter or "").split(",") if item.strip()}
    rows = []
    for path in sorted(run_root.glob("*/*/chunk_*.json")):
        chunk = read_json(path)
        if chunk.get("status") not in requested:
            continue
        if wanted and chunk.get("document_id") not in wanted:
            continue
        rows.append({"path": str(path.relative_to(PILOT_ROOT)), "chunk": chunk})
    return rows


def load_chunks_by_keys(original_run: str, keys, output_dir: str | None = None) -> list[dict]:
    """Read named chunk artifacts for a directed supplement, whatever their terminal status.

    A knowledge gap found by the coverage ruler usually sits in a chunk the Validator already accepted, so the
    recovery selector (`load_failed_chunks`, which refuses VALID by design) is the wrong door here.
    """
    wanted = {(doc, profile, f"{str(chunk):0>3}") for doc, profile, chunk in keys}
    run_root = resolve_run_root(original_run, output_dir)
    rows = []
    for path in sorted(run_root.glob("*/*/chunk_*.json")):
        chunk = read_json(path)
        key = (chunk.get("document_id"), chunk.get("profile_id"), f"{str(chunk.get('chunk_id')):0>3}")
        if key in wanted:
            rows.append({"path": str(path.relative_to(PILOT_ROOT)), "chunk": chunk, "key": key})
    missing = sorted(wanted - {row["key"] for row in rows})
    if missing:
        raise ValueError(f"directed supplement keys not present in {run_root.name}: {missing}")
    return rows


def filter_directed_task_rows(task_rows: list[dict], only_task_ids) -> tuple[list[dict], dict]:
    """Restrict the knowledge channels to the tasks a coverage check proved were never worked through."""
    requested = sorted({str(item) for item in only_task_ids or []})
    if not requested:
        return list(task_rows or []), {"enabled": False, "requested": [], "matched": [], "unplanned": [],
                                       "dropped": []}
    rows = [row for row in (task_rows or []) if isinstance(row, dict) and row.get("task_id") in requested]
    matched = sorted(row["task_id"] for row in rows)
    return rows, {"enabled": True, "requested": requested, "matched": matched,
                  "unplanned": sorted(set(requested) - set(matched)),
                  "dropped": sorted({row.get("task_id") for row in (task_rows or [])
                                     if row.get("task_id")} - set(requested))}


def merge_supplement_payload(original: dict, supplement: dict, doc_id: str, profile: str,
                             allowed_element_ids: set[str], schema: dict) -> dict:
    """Add a directed pass to the accepted first-pass payload and re-gate the union through the same Validator."""
    merged = merge_payloads([copy.deepcopy(original or {}), copy.deepcopy(supplement or {})], doc_id, profile)
    errors = validate_payload(merged, allowed_element_ids, doc_id, profile, schema)
    before = (len((original or {}).get("records") or []), len((original or {}).get("relations") or []))
    return {"payload": merged, "errors": errors,
            "first_pass_records": before[0], "first_pass_relations": before[1],
            "added_records": len(merged["records"]) - before[0],
            "added_relations": len(merged["relations"]) - before[1],
            "kept_first_pass_records": sum(1 for row in merged["records"] if str(row.get("record_id")).startswith("S0_")),
            "kept_first_pass_relations": sum(1 for row in merged["relations"] if str(row.get("relation_id")).startswith("S0_"))}


def build_recovery_run(cfg: dict, original_run: str, document_filter: str | None = None,
                       only: list[tuple[str, str, str]] | None = None, params: dict | None = None,
                       statuses: tuple[str, ...] = RECOVERABLE_STATUSES,
                       recovery_root: str | None = None,
                       directed: dict[tuple[str, str, str], list[str]] | None = None) -> dict:
    """Run the recovery engine over the historical failed chunks and write an isolated run directory.

    `directed` switches the pass from status-repair to knowledge-supplement: the caller names chunks and the
    planned task ids the coverage ruler found unworked, the channels for those chunks are cut down to exactly
    those tasks, and each result is merged back onto the accepted first-pass payload and re-gated.
    """
    from pilot_llm_workflow import load_prompt_material  # imported here so the module stays import-light

    import os

    effective = dict(cfg["llm"])
    effective["max_concurrent_requests"] = 1  # the pilot is a serial-rescue workload by decision, not by default
    effective["max_context_chars_per_call"] = params["request_context_chars"]
    api_key = os.environ.get(effective.get("api_key_env", "LLM_API_KEY"), "")
    if not api_key:
        raise RuntimeError("Missing credential: the key is injected into the process environment only and never written.")
    api_base = os.environ.get(effective.get("api_base_env", "LLM_API_BASE"), effective["default_api_base"])
    model = os.environ.get(effective.get("model_env", "LLM_MODEL"), effective["default_model"])
    service = PilotLLMClient(model=model, api_base=api_base, api_key=api_key,
                             temperature=effective.get("temperature", 0.1), max_tokens=effective.get("max_tokens", 24000),
                             timeout_seconds=effective.get("request_timeout_seconds", 600))

    schema, runtime, terms, by_ref, crosswalk = load_prompt_material(cfg)
    alias_index = build_endpoint_alias_index(schema, terms)
    prep = read_json(PILOT_ROOT / cfg["output_dir"] / "preprocessing_manifest.json")
    docs = {row["document_id"]: row for row in prep.get("documents", [])}
    route_manifest = read_json(PILOT_ROOT / cfg["output_dir"] / "route_plan_manifest.json")
    route_rows = {row["document_id"]: row for row in route_manifest["plans"]}

    run_id = datetime.now(timezone.utc).strftime("recovery_run_%Y%m%dT%H%M%SZ")
    # `output/` holds the P4 / S02.4b baselines every comparison is measured against, so a pass that belongs
    # to another tree writes under that tree. The default keeps the historical location.
    run_root = PILOT_ROOT / (recovery_root or "output") / "auto_recovery" / run_id
    schema_version = schema["schema_metadata"]["version"]
    results = []
    if directed:
        if document_filter or only:
            raise ValueError("directed supplement passes select by chunk key; document_filter/only do not apply")
        selected = load_chunks_by_keys(original_run, directed.keys(), output_dir=cfg["output_dir"])
    else:
        selected = load_failed_chunks(original_run, document_filter, statuses, output_dir=cfg["output_dir"])
        for row in selected:
            chunk = row["chunk"]
            row["key"] = (chunk["document_id"], chunk["profile_id"], f"{chunk['chunk_id']:0>3}")
    if only:
        wanted_keys = {(doc, profile, f"{str(chunk):0>3}") for doc, profile, chunk in only}
        selected = [row for row in selected if row["key"] in wanted_keys]

    for row in selected:
        chunk = row["chunk"]
        doc_id, profile = chunk["document_id"], chunk["profile_id"]
        doc = docs.get(doc_id)
        if not doc or doc.get("status") != "PASS":
            results.append({"document_id": doc_id, "profile_id": profile, "status": "FAILED",
                            "validator_errors": ["DOCUMENT_NOT_PREPROCESSED"], "units": 0, "llm_calls": 0})
            continue
        route_path = PILOT_ROOT / route_rows[doc_id]["route_plan_path"]
        plan = read_json(route_path)
        ir = read_json(PILOT_ROOT / doc["document_ir"])
        anchor_index = anchor_index_from_ir(ir)
        contexts = build_profile_contexts(doc, plan, ir, by_ref, cfg)
        profile_payload = contexts.get(profile)
        units = [unit for unit in chunk.get("source_units", []) if isinstance(unit, dict) and unit.get("element_id")]
        if not profile_payload or not units:
            results.append({"document_id": doc_id, "profile_id": profile, "chunk_id": chunk.get("chunk_id"),
                            "status": "FAILED", "validator_errors": ["RECOVERY_INPUT_UNAVAILABLE"],
                            "units": len(units), "llm_calls": 0, "recovery_rounds": 0, "original_chunk": row["path"]})
            continue
        profile_tasks = [task for task in plan.get("extraction_task_plan", {}).get("extraction_tasks", [])
                         if task.get("profile_id") == profile]
        channel_tasks = profile_tasks
        directed_filter = None
        if directed:
            channel_tasks, directed_filter = filter_directed_task_rows(profile_tasks, directed.get(row["key"]))
            if directed_filter["unplanned"]:
                # The ruler only ever names ids from this profile's plan, so an unmatched id means the caller and
                # the plan disagree. Asking the smaller subset would hide that, so fail the chunk without a call.
                outcome = {"document_id": doc_id, "profile_id": profile, "chunk_id": chunk.get("chunk_id"),
                           "status": "FAILED", "units": 0, "llm_calls": 0, "recovery_rounds": 0, "splits": 0,
                           "truncations": 0, "transient_failures": 0, "parse_failures": 0, "prompt_tokens": 0,
                           "completion_tokens": 0, "wall_seconds": 0.0, "records": 0, "relations": 0,
                           "unresolved": 0, "demoted_relations": 0, "subtasks_empty": 0, "subtask_coverage": {},
                           "knowledge_channels": None, "knowledge_channel_stats": {}, "round_log": [],
                           "sample_identity_channel": {"status": sample_identity_channel_status(doc_id), "attached": False},
                           "attempt_log": [], "advisory_findings": [], "original_chunk": row["path"],
                           "directed_filter": directed_filter,
                           "validator_errors": ["DIRECTED_TASK_IDS_NOT_PLANNED:" + ",".join(directed_filter["unplanned"])],
                           "error_classes": {"DIRECTED_TASK_IDS_NOT_PLANNED": len(directed_filter["unplanned"])}}
                write_json(run_root / doc_id / profile / f"chunk_{chunk.get('chunk_id'):0>3}.json", outcome)
                results.append({key: value for key, value in outcome.items() if key != "payload"})
                continue
        plan_for_profile = {**plan, "extraction_task_plan": {**plan.get("extraction_task_plan", {}),
                                                             "extraction_tasks": channel_tasks}}
        allowed = {unit["element_id"] for unit in units}
        tasks = filter_route_tasks_for_chunk(profile_payload["route_tasks"], allowed)
        local_hit_ids = {mention.get("hit_id") for route in profile_payload["route_tasks"] for mention in route.get("mentions", [])
                         if mention.get("hit_id") and isinstance((mention.get("source_anchor") or {}).get("element_id"), str)
                         and (mention.get("source_anchor") or {}).get("element_id") in allowed}
        relations = compact_relation_candidates(profile_payload["relation_candidates"], allowed, local_hit_ids)
        full_evidence = locate_document_evidence(plan_for_profile, ir, chunk_element_ids=allowed,
                                                 alias_index=alias_index)
        profile_contract = compile_profile_contract(schema=schema, runtime=runtime, profile=profile, tasks=tasks,
                                                   relations=relations, term_index=by_ref, crosswalk=crosswalk)
        prompt_contract = {key: value for key, value in profile_contract.items() if key != "blocked_predicates"}
        try:
            outcome = recover_chunk(cfg, service, doc, profile, units, profile_payload["route_tasks"],
                                    profile_payload["relation_candidates"], schema, prompt_contract, anchor_index,
                                    params, knowledge={"task_rows": channel_tasks, "evidence": full_evidence})
        except Exception as error:  # one malformed object must not cost the remaining chunks their work
            outcome = {"document_id": doc_id, "profile_id": profile, "status": "FAILED",
                       "error_classes": {"MODEL_PAYLOAD_SHAPE": 1},
                       "validator_errors": [f"RECOVERY_ABORTED_{type(error).__name__}: {error}"],
                       "traceback": traceback.format_exc(limit=6),
                       "units": len(units), "records": 0, "relations": 0, "unresolved": 0, "demoted_relations": 0,
                       "llm_calls": 0, "recovery_rounds": 0, "splits": 0, "truncations": 0,
                       "transient_failures": 0, "parse_failures": 0, "prompt_tokens": 0,
                       "completion_tokens": 0, "wall_seconds": 0.0, "subtask_coverage": {},
                       "round_log": [], "attempt_log": [], "advisory_findings": [],
                       "aborted": True,
                       # The per-chunk ledger dies with the exception, so these zeros understate the calls
                       # already paid for; the flag keeps that gap visible instead of reporting a free failure.
                       "calls_unrecorded": True}
        outcome.setdefault("knowledge_channels", None)
        outcome["original_chunk"] = row["path"]
        outcome["chunk_id"] = chunk.get("chunk_id")
        outcome["evidence_localization"] = compact_evidence_report(full_evidence)
        if directed_filter:
            outcome["directed_filter"] = directed_filter
        outcome["pass_kind"] = "directed_supplement" if directed is not None else "status_recovery"
        if directed is not None:
            supplement_status = outcome["status"]
            supplement_errors = list(outcome.get("validator_errors") or [])
            first_pass = chunk.get("payload") if isinstance(chunk.get("payload"), dict) else chunk
            citable = set(outcome.get("citable_element_ids") or []) | set(
                chunk.get("citable_element_ids") or chunk.get("source_element_ids") or [])
            merge = merge_supplement_payload(first_pass, outcome.get("payload") or {}, doc_id, profile, citable, schema)
            adopt = supplement_status == "VALID" and not merge["errors"]
            outcome["directed_merge"] = {**{key: value for key, value in merge.items() if key not in {"payload", "errors"}},
                                         "supplement_status": supplement_status,
                                         "supplement_errors": supplement_errors,
                                         "merged_errors": merge["errors"],
                                         "adopted": adopt,
                                         "citable_element_ids": sorted(citable)}
            if adopt:
                outcome["payload"] = merge["payload"]
                outcome["records"] = len(merge["payload"]["records"])
                outcome["relations"] = len(merge["payload"]["relations"])
                outcome["unresolved"] = len(merge["payload"]["unresolved"])
                outcome["validator_errors"] = []
            else:
                # The union is kept as a preview, never as the payload: an unvalidated merge must not
                # become formal knowledge just because the supplement half passed on its own.
                outcome["merged_preview_payload"] = merge["payload"]
                outcome["directed_merge"]["preview_kept"] = True
                outcome["payload"] = outcome.get("payload") or {}
                outcome["status"] = "FAILED"
                outcome["validator_errors"] = supplement_errors or [f"MERGED_PAYLOAD_REJECTED:{len(merge['errors'])}"]
                outcome["error_classes"] = classify_errors(outcome["validator_errors"])
        write_json(run_root / doc_id / profile / f"chunk_{chunk.get('chunk_id'):0>3}.json", outcome)
        results.append({key: value for key, value in outcome.items()
                        if key not in {"payload", "merged_preview_payload"}})

    ledger = {"VALID": sum(1 for row in results if row["status"] == "VALID"),
              "FAILED": sum(1 for row in results if row["status"] == "FAILED"),
              "planned": len(results), "NEEDS_REVIEW_as_final_state": 0}
    merges = [row.get("directed_merge") or {} for row in results if row.get("directed_merge")]
    filters = [row.get("directed_filter") or {} for row in results if row.get("directed_filter")]
    directed_summary = None
    if directed is not None:
        def _union(field):
            return sorted({value for row in filters for value in (row.get(field) or [])})
        requested_ids = sorted({task_id for ids in directed.values() for task_id in ids})
        matched_ids = _union("matched")
        directed_summary = {
            "requested_chunks": len(directed),
            "requested_task_ids": requested_ids,
            "chunks_reached": len(results),
            "chunks_without_llm_call": sum(1 for row in results if not row.get("llm_calls")),
            "matched_task_ids": matched_ids,
            "unplanned_task_ids": _union("unplanned"),
            "dropped_task_ids": _union("dropped"),
            "tasks_requested_but_not_matched": sorted(set(requested_ids) - set(matched_ids)),
            "merge_rows": len(merges),
            "adopted_merges": sum(1 for row in merges if row.get("adopted")),
            "rejected_merges": sum(1 for row in merges if not row.get("adopted")),
            "first_pass_records_kept": sum(row.get("kept_first_pass_records", 0) for row in merges),
            "first_pass_relations_kept": sum(row.get("kept_first_pass_relations", 0) for row in merges),
            "added_records": sum(row.get("added_records", 0) for row in merges if row.get("adopted")),
            "added_relations": sum(row.get("added_relations", 0) for row in merges if row.get("adopted")),
            "contract": "A directed pass asks only the named planned tasks, then merges onto the accepted "
                        "first-pass payload and re-runs the unchanged strict Validator on the union. A union that "
                        "fails is reported FAILED and never adopted.",
        }
    manifest = {
        "run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat(),
        "pass_kind": "directed_supplement" if directed is not None else "status_recovery",
        "directed": directed_summary,
        "recovers_run": original_run,
        "recovery_output_root": recovery_root or "output",
        "recovered_run_root": str(resolve_run_root(original_run, cfg["output_dir"]).relative_to(PILOT_ROOT)),
        "recoverable_statuses": list(statuses) if directed is None else [],
        "model": model,
        "api_base_host": re.sub(r"/+$", "", api_base).split("/")[2] if "://" in api_base else "configured",
        "terminal_states": ["VALID", "FAILED"],
        "needs_review_policy": "NEEDS_REVIEW is an internal per-round signal only. It is never a final state and never written to formal results.",
        "validator": {"function": "pilot_llm_workflow.validate_payload", "modified": False,
                      "semantics": "The same unchanged strict Validator gates every recovery round and the merged result."},
        "parameters": params, "ledger": ledger,
        "totals": {"llm_calls": sum(row.get("llm_calls", 0) for row in results),
                   "subtasks_total": sum((row.get("subtask_coverage") or {}).get("total", 0) for row in results),
                   "subtasks_recovered": sum((row.get("subtask_coverage") or {}).get("recovered", 0) for row in results),
                   "recovery_rounds": sum(row.get("recovery_rounds", 0) for row in results),
                   "splits": sum(row.get("splits", 0) for row in results),
                   "truncations": sum(row.get("truncations", 0) for row in results),
                   "transient_failures": sum(row.get("transient_failures", 0) for row in results),
                   "prompt_tokens": sum(row.get("prompt_tokens", 0) for row in results),
                   "completion_tokens": sum(row.get("completion_tokens", 0) for row in results),
                   "wall_seconds": round(sum(row.get("wall_seconds", 0) for row in results), 1),
                   "records": sum(row.get("records", 0) for row in results),
                   "relations": sum(row.get("relations", 0) for row in results),
                   "unresolved": sum(row.get("unresolved", 0) for row in results),
                   "demoted_relations": sum(row.get("demoted_relations", 0) for row in results),
                   "supplement_added_records": sum(row.get("added_records", 0) for row in merges if row.get("adopted")),
                   "supplement_added_relations": sum(row.get("added_relations", 0) for row in merges if row.get("adopted")),
                   "subtasks_empty": sum(row.get("subtasks_empty", 0) for row in results)},
        "strategy_map": STRATEGY_BY_CLASS, "chunks": results,
        "knowledge_channels": {
            "channel_version": KNOWLEDGE_CHANNEL_VERSION,
            "chunks_with_channels": sum(1 for row in results if (row.get("knowledge_channel_stats") or {}).get("directives") is not None),
            "chunks_without_channels": sum(1 for row in results if not (row.get("knowledge_channel_stats") or {})),
            "task_directives_injected": sum((row.get("knowledge_channel_stats") or {}).get("directives", 0) for row in results),
            "directives_with_located_evidence": sum((row.get("knowledge_channel_stats") or {}).get("directives_with_located_evidence", 0)
                                                    for row in results),
            "evidence_snippets_injected": sum((row.get("knowledge_channel_stats") or {}).get("snippets", 0) for row in results),
            "split_chunks": [{"chunk": f"{row['document_id']}/{row['profile_id']}/{row.get('chunk_id')}",
                              "leaf_directives": (row.get("subtask_coverage") or {}).get("leaf_directives")}
                             for row in results if (row.get("subtask_coverage") or {}).get("total", 0) > 1],
        },
    }
    write_json(run_root / "run_manifest.json", manifest)
    return manifest
