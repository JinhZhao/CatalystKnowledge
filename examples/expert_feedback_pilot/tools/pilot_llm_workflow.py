"""Real-LLM extraction and HTML review reports for the isolated expert pilot."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import yaml


SCRIPT = Path(__file__).resolve()
PILOT_ROOT = SCRIPT.parents[1]
REPO_ROOT = SCRIPT.parents[3]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from catalyst_knowledge.core.llm_service import ChatMessage, ChatResponse, LLMOutputTruncated  # noqa: E402
from schema_prompt_compiler import compile_profile_contract, compile_system_prompt, load_schema_and_runtime  # noqa: E402
from targeted_evidence_locator import (  # noqa: E402
    build_endpoint_alias_index,
    compact_evidence_report,
    locate_document_evidence,
)


class PilotLLMClient:
    """OpenAI-compatible client with explicit timeout and no hidden SDK retries."""

    def __init__(self, model: str, api_base: str, api_key: str, temperature: float, max_tokens: int, timeout_seconds: int):
        import httpx
        import openai

        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.client = openai.OpenAI(
            api_key=api_key,
            base_url=api_base,
            timeout=httpx.Timeout(float(timeout_seconds), connect=30.0),
            max_retries=0,
        )

    def chat(self, messages: list[ChatMessage], response_format: dict | None = None) -> ChatResponse:
        kwargs = {
            "model": self.model,
            "messages": [{"role": message.role, "content": message.content} for message in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if response_format:
            kwargs["response_format"] = response_format
        response = self.client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        content = choice.message.content or ""
        finish_reason = getattr(choice, "finish_reason", None)
        usage = {
            "prompt_tokens": response.usage.prompt_tokens if response.usage else None,
            "completion_tokens": response.usage.completion_tokens if response.usage else None,
        }
        if finish_reason == "length":
            error = LLMOutputTruncated(self.max_tokens, self.model, f"content_length={len(content)} chars")
            error.response_usage = usage
            error.response_finish_reason = finish_reason
            error.response_content_chars = len(content)
            raise error
        return ChatResponse(content=content, model=self.model, usage=usage, finish_reason=finish_reason)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


CHUNK_STATUSES = ("VALID", "NEEDS_REVIEW", "LLM_CALL_FAILED", "NOT_RUN")


def chunk_ledger(statuses: list[str]) -> dict:
    ledger = {key: 0 for key in CHUNK_STATUSES}
    ledger["planned"] = len(statuses)
    for status in statuses:
        ledger[status if status in ledger else "NOT_RUN"] += 1
    return ledger


def derive_run_status(ledger: dict) -> str:
    """A run is COMPLETE only when every planned chunk reached a terminal state with no failures."""
    if ledger.get("planned", 0) <= 0:
        return "NOT_STARTED"
    succeeded = ledger.get("VALID", 0) + ledger.get("NEEDS_REVIEW", 0)
    if succeeded == 0:
        return "NOT_STARTED"
    if ledger.get("LLM_CALL_FAILED", 0) or ledger.get("NOT_RUN", 0):
        return "PARTIAL"
    if ledger.get("NEEDS_REVIEW", 0):
        return "NEEDS_REVIEW"
    return "COMPLETE" if ledger.get("VALID", 0) == ledger["planned"] else "LEDGER_INCOMPLETE"


def document_status(ledger: dict) -> str:
    """Per-document roll-up: PASS only when every planned chunk is VALID."""
    derived = derive_run_status(ledger)
    return "PASS" if derived == "COMPLETE" else derived


def html_chunk_status_counts(ledger: dict) -> dict[str, int]:
    """Return the HTML summary columns without mixing invalid candidates into valid counts."""
    return {
        "schema_valid": int(ledger.get("VALID", 0)),
        "schema_invalid": int(ledger.get("NEEDS_REVIEW", 0)),
        "call_failed": int(ledger.get("LLM_CALL_FAILED", 0)),
        "not_run": int(ledger.get("NOT_RUN", 0)),
    }


def config() -> dict:
    cfg = yaml.safe_load((PILOT_ROOT / "pilot_config.yaml").read_text(encoding="utf-8"))["pilot"]
    # 未设置时行为与历史一致；设置后抽取 run 与 latest 指针都落在该工作区内，历史 output/ 不被改写。
    if os.environ.get("P5_OUTPUT_DIR"):
        cfg["output_dir"] = os.environ["P5_OUTPUT_DIR"]
    if os.environ.get("P5_LLM_MAX_TOKENS"):
        cfg["llm"]["max_tokens"] = int(os.environ["P5_LLM_MAX_TOKENS"])
    return cfg


def load_prompt_material(cfg: dict):
    schema_path = (PILOT_ROOT / cfg["schema"]).resolve()
    runtime_path = (PILOT_ROOT / cfg["runtime_registry"]).resolve()
    schema, runtime, compiled_record_types = load_schema_and_runtime(schema_path, runtime_path)
    schema["_supported_record_types"] = sorted(compiled_record_types)
    schema["_profile_record_types"] = {row["profile_id"]: row.get("candidate_record_types", []) for row in runtime.get("extraction_profiles", [])}
    terms_path = (PILOT_ROOT / cfg["registry_terms"]).resolve()
    terms = []
    by_ref = {}
    with terms_path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            item = json.loads(line)
            terms.append(item)
            by_ref[(item.get("registry_id"), item.get("term_id"))] = item
    crosswalk_path = (PILOT_ROOT / "../../docs/expert_feedback/normalized/" / runtime["runtime_registry"]["predicate_crosswalk_ref"]).resolve()
    crosswalk = yaml.safe_load(crosswalk_path.read_text(encoding="utf-8"))["crosswalk"]["rows"]
    return schema, runtime, terms, by_ref, crosswalk


def label_for(ref: dict | None, by_ref: dict) -> str | None:
    if not ref:
        return None
    term = by_ref.get((ref.get("registry_id"), ref.get("term_id")), {})
    label = term.get("canonical_label")
    if isinstance(label, dict):
        return label.get("en") or label.get("zh")
    return label or term.get("original_label")


def build_profile_contexts(doc: dict, plan: dict, ir: dict, by_ref: dict, cfg: dict) -> dict[str, list[dict]]:
    elements = ir.get("elements", [])
    index_by_id = {item["element_id"]: i for i, item in enumerate(elements)}
    profiles = {}
    neighbor_count = cfg["extraction"].get("neighboring_elements_each_side", 1)
    max_aliases = cfg["extraction"].get("max_examples_of_aliases_per_term", 12)

    for route in plan.get("routes", []):
        profile = route.get("profile_id")
        group = profiles.setdefault(profile, {"route_tasks": {}, "elements": {}})
        vocab = route.get("vocabulary_ref")
        task_summary = {
            "route_task_id": route.get("route_task_id"),
            "record_family": route.get("registry_family"),
            "profile_id": profile,
            "term_match_status": route.get("mapping_status"),
            "vocabulary_ref": vocab,
            "expert_label": label_for(vocab, by_ref),
            "feature_template": route.get("feature_template"),
            "mention_count": route.get("mention_count", 0),
            "source_anchors": route.get("source_anchors", []),
            "surface_forms": list(dict.fromkeys(m.get("surface_form", "") for m in route.get("mentions", []) if m.get("surface_form")))[:max_aliases],
            "mention_refs": [
                {"surface_form": mention.get("surface_form"), "element_id": (mention.get("source_anchor") or {}).get("element_id")}
                for mention in route.get("mentions", [])
                if mention.get("surface_form") and (mention.get("source_anchor") or {}).get("element_id")
            ],
        }
        group["route_tasks"][route_summary_key(route)] = task_summary

        element_ids = set()
        for mention in route.get("mentions", []):
            anchor = mention.get("source_anchor") or {}
            if anchor.get("element_id"):
                element_ids.add(anchor["element_id"])
        for anchor in route.get("source_anchors", []):
            if anchor.get("element_id"):
                element_ids.add(anchor["element_id"])

        for element_id in list(element_ids):
            index = index_by_id.get(element_id)
            if index is None:
                continue
            primary = elements[index]
            page = primary.get("page")
            for neighbor_index in range(max(0, index - neighbor_count), min(len(elements), index + neighbor_count + 1)):
                candidate = elements[neighbor_index]
                if candidate.get("text") and (candidate.get("page") == page or primary.get("page") is None):
                    group["elements"][candidate["element_id"]] = candidate

    # Include source-grounded relation cue contexts as candidate relation hints.
    relation_candidates = plan.get("relation_candidates", [])
    for relation in relation_candidates:
        related_ids = relation.get("nearby_hit_ids", [])
        if not related_ids:
            # Relation cue itself is still useful context when it shares a profile source unit.
            anchor = relation.get("source_anchor") or {}
            element_id = anchor.get("element_id")
            if element_id in index_by_id:
                source = elements[index_by_id[element_id]]
                profiles.setdefault("mechanism_argument_and_evidence", {"route_tasks": {}, "elements": {}})["elements"][element_id] = source

    results = {}
    for profile, group in profiles.items():
        tasks = list(group["route_tasks"].values())
        # Keep relation cues only when the page unit is already in this profile context.
        context_element_ids = set(group["elements"])
        rels = [r for r in relation_candidates if (r.get("source_anchor") or {}).get("element_id") in context_element_ids]
        context_units = []
        for element in sorted(group["elements"].values(), key=lambda item: (item.get("page") or 0, item["element_id"])):
            anchor = element.get("source_anchor") or {}
            context_units.append({
                "element_id": element["element_id"],
                "element_type": element.get("element_type"),
                "page": element.get("page"),
                "locator": anchor.get("locator"),
                "bbox": anchor.get("bbox"),
                "text": element.get("text", ""),
            })
        results[profile] = {"route_tasks": tasks, "context_units": context_units, "relation_candidates": rels}
    return results


def route_summary_key(route: dict) -> str:
    vocab = route.get("vocabulary_ref") or {}
    return "|".join((str(vocab.get("registry_id") or route.get("registry_family")), str(vocab.get("term_id") or route.get("route_task_id")), str(route.get("profile_id"))))


def filter_route_tasks_for_chunk(route_tasks: list[dict], allowed_element_ids: set[str]) -> list[dict]:
    """Keep local entity hits only; deduplicate forms and remove repeated anchor metadata."""
    filtered = []
    for task in route_tasks:
        local_mentions = [row for row in task.get("mention_refs", []) if row.get("element_id") in allowed_element_ids]
        local_ids = list(dict.fromkeys(row["element_id"] for row in local_mentions if row.get("element_id")))
        if not local_ids:
            local_ids = list(dict.fromkeys(
                anchor.get("element_id") for anchor in task.get("source_anchors", [])
                if anchor.get("element_id") in allowed_element_ids
            ))
        if not local_ids:
            continue
        surface_forms = list(dict.fromkeys(row["surface_form"] for row in local_mentions if row.get("surface_form")))[:4]
        if not surface_forms:
            surface_forms = task.get("surface_forms", [])[:2]
        template = task.get("feature_template")
        if isinstance(template, dict):
            keep = ("template_id", "axes_or_quantities", "feature_kinds", "typical_assignments",
                    "typical_feature_attributes", "open_vocabulary_trigger_terms", "note")
            template = {key: template[key] for key in keep if key in template}
        filtered.append({
            "route_task_id": task.get("route_task_id"),
            "record_family": task.get("record_family"),
            "term_match_status": task.get("term_match_status", task.get("mapping_status")),
            "vocabulary_ref": task.get("vocabulary_ref"),
            "expert_label": task.get("expert_label"),
            "feature_template": template,
            "surface_forms": surface_forms,
            "source_anchors": [{"element_id": element_id} for element_id in local_ids],
        })
    return filtered


def compact_relation_candidates(relations: list[dict], allowed_element_ids: set[str], allowed_hit_ids: set[str] | None = None) -> list[dict]:
    """Pass only relation identity/mapping and local cue anchor; source text is already in source_units."""
    compact = []
    seen = set()
    for row in relations:
        anchor = row.get("source_anchor") or {}
        element_id = anchor.get("element_id")
        if element_id not in allowed_element_ids:
            continue
        key = (row.get("canonical_predicate"), row.get("surface_form"), element_id, row.get("source_relation_id"))
        if key in seen:
            continue
        seen.add(key)
        compact.append({
            "relation_candidate_id": row.get("relation_candidate_id"),
            "source_relation_id": row.get("source_relation_id"),
            "canonical_predicate": row.get("canonical_predicate"),
            "mapping_status": row.get("mapping_status"),
            "directionality": row.get("directionality"),
            "surface_form": row.get("surface_form"),
            "nearby_hit_ids": [hit_id for hit_id in row.get("nearby_hit_ids", []) if allowed_hit_ids is None or hit_id in allowed_hit_ids],
            "source_anchor": {"document_id": anchor.get("document_id"), "element_id": element_id},
        })
    return compact


def filter_profiles_to_scope(contexts: dict, document_id: str,
                             scope_filter: set[tuple[str, str]] | None) -> tuple[dict, set[tuple[str, str]]]:
    """Keep only the requested (document, profile) pairs, and report which requested pairs had contexts.

    A requested pair that produced no context must stay visible as missing, not be silently dropped.
    """
    if scope_filter is None:
        return contexts, set()
    seen = {(document_id, profile) for profile in contexts if (document_id, profile) in scope_filter}
    kept = {profile: payload for profile, payload in contexts.items() if (document_id, profile) in scope_filter}
    return kept, seen


def make_chunks(profile_payload: dict, max_chars: int) -> list[dict]:
    units = profile_payload["context_units"]
    chunks = []
    current = []
    current_size = 0
    for unit in units:
        serialized = json.dumps(unit, ensure_ascii=False)
        if len(serialized) <= max_chars:
            if current and current_size + len(serialized) > max_chars:
                chunks.append(current)
                current, current_size = [], 0
            current.append(unit)
            current_size += len(serialized)
        else:
            # Preserve the same source element anchor across text slices.
            text = unit.get("text", "")
            slice_size = max(1000, max_chars - 1000)
            for start in range(0, len(text), slice_size):
                fragment = dict(unit)
                fragment["text"] = text[start:start + slice_size]
                fragment["text_slice"] = [start, min(len(text), start + slice_size)]
                if current:
                    chunks.append(current)
                    current, current_size = [], 0
                chunks.append([fragment])
    if current:
        chunks.append(current)
    return chunks


KNOWLEDGE_CHANNEL_VERSION = "p5_s026_u10b_task_and_evidence_channels_v1"
SAMPLE_CHANNEL_VERSION = "p5_s027_t02_sample_identity_channel_v1"
# T02 登记表只覆盖这三篇；其余文档不构造通道，台账显式记为超出范围而不是空通道
SAMPLE_CHANNEL_DOCS = ("DOC009", "FU003", "FU001-SI1")
SAMPLE_CHANNEL_OFF = {"0", "off", "false", "no"}
# 只有随通道逐字送出引文的单元才允许被 source_anchors 引用
SAMPLE_QUOTE_FIELDS = ("evidence", "role_cues", "characterization_targets", "preparation", "cross_unit_links")
SNIPPET_QUOTE_CHARS = 220
MAX_SNIPPETS_PER_ROLE = 3
MAX_SNIPPETS_PER_CHUNK = 40
GUIDANCE_TEXT_CHARS = {"guardrail": 240, "qualifier_handling": 200, "rule_semantics": 200, "endpoint_gap_note": 200,
                       "planner_intent": 120}
EVIDENCE_ROLES = (("subject_evidence", "subject"), ("object_evidence", "object"))


def _snippet_quote(row: dict, quote_chars: int) -> str:
    """Return a verbatim slice of the element text that keeps the matched form in view."""
    text = str(row.get("context") or row.get("verbatim_quote") or "")
    if not text:
        return ""
    if len(text) <= quote_chars:
        return text
    form = str(row.get("matched_form") or "")
    position = text.lower().find(form.lower()) if form else -1
    if position < 0:
        return text[:quote_chars]
    start = max(0, position - quote_chars // 3)
    return text[start:start + quote_chars]


def _candidate_terms(candidates: list[dict], limit: int = 4) -> tuple[list[str], list[str]]:
    terms, forms = [], []
    for row in candidates or []:
        if not isinstance(row, dict):
            continue
        registry_id, term_id = row.get("registry_id"), row.get("term_id")
        if registry_id or term_id:
            term = f"{registry_id}:{term_id}"
            if term not in terms and len(terms) < limit:
                terms.append(term)
        for anchor in row.get("source_anchors") or []:
            if isinstance(anchor, dict):
                form = anchor.get("surface_form")
                if isinstance(form, str) and form.strip() and form not in forms and len(forms) < limit:
                    forms.append(form.strip())
    return terms, forms


def build_knowledge_channels(task_rows: list[dict], evidence_report: dict | None, allowed_element_ids: set[str],
                             anchor_index: dict[str, dict], *,
                             snippet_quote_chars: int = SNIPPET_QUOTE_CHARS,
                             max_snippets_per_role: int = MAX_SNIPPETS_PER_ROLE,
                             max_snippets_per_chunk: int = MAX_SNIPPETS_PER_CHUNK) -> dict:
    """Turn the expert-knowledge plan and its located evidence into request payload channels (P5-S02.6 U10b).

    PI §2 requires that the extraction tasks, the located evidence and the expert guidance behind them enter
    the *model request*, not only the ledger. Everything here is derived from data the pipeline already
    produced: task rows from the planner, evidence rows from the targeted locator (verbatim slices of this
    document's IR elements), and positions from the single IR anchor index, so no new claim is invented.

    Chunk relevance is a filter, not a silence: a directive is sent when one of its endpoints or located
    forms touches this chunk's elements, and the tasks left out are counted in `channel_stats` instead of
    vanishing.
    """
    evidence_by_id = {row.get("task_id"): row for row in (evidence_report or {}).get("tasks", []) or []}
    snippets: list[dict] = []
    snippet_keys: dict[tuple[str, str], str] = {}
    dropped_by_cap = 0

    def add_snippet(row: dict, role: str) -> str | None:
        nonlocal dropped_by_cap
        element_id = row.get("element_id")
        quote = _snippet_quote(row, snippet_quote_chars)
        if not element_id or not quote:
            return None
        key = (element_id, quote[:60].lower())
        existing = snippet_keys.get(key)
        if existing:
            for snippet in snippets:
                if snippet["snippet_id"] == existing and role not in snippet["roles"]:
                    snippet["roles"].append(role)
            return existing
        if len(snippets) >= max_snippets_per_chunk:
            dropped_by_cap += 1
            return None
        entry = anchor_index.get(element_id) or {}
        reference = entry.get("source_anchor") or {}
        snippet_id = f"S{len(snippets) + 1:02d}"
        snippets.append({
            "snippet_id": snippet_id,
            "element_id": element_id,
            "element_type": entry.get("element_type") or row.get("element_type"),
            "page": reference.get("page", entry.get("page")),
            "locator": reference.get("locator"),
            "matched_form": row.get("matched_form"),
            "quote": quote,
            "verbatim": bool(row.get("verified_verbatim")),
            "in_chunk": element_id in allowed_element_ids,
            "roles": [role],
        })
        snippet_keys[key] = snippet_id
        return snippet_id

    directives: list[dict] = []
    skipped = {"not_prompt_eligible": 0, "no_evidence_row": 0, "not_relevant_to_chunk": 0}
    skipped_ids = {key: [] for key in skipped}
    for task in task_rows or []:
        if not isinstance(task, dict) or not task.get("task_id"):
            continue
        if not task.get("prompt_eligible"):
            skipped["not_prompt_eligible"] += 1
            skipped_ids["not_prompt_eligible"].append(task["task_id"])
            continue
        report = evidence_by_id.get(task["task_id"])
        if report is None:
            skipped["no_evidence_row"] += 1
            skipped_ids["no_evidence_row"].append(task["task_id"])
            continue
        chunk_hit = bool(set(report.get("anchor_element_ids") or []) & set(allowed_element_ids)) or any(
            bool(search.get("located_in_chunk")) for search in report.get("missing_endpoint_search") or [])
        if not chunk_hit:
            skipped["not_relevant_to_chunk"] += 1
            skipped_ids["not_relevant_to_chunk"].append(task["task_id"])
            continue
        directive_snippets: list[dict] = []
        directive_roles: set[tuple[str, str]] = set()
        surface_forms: dict[str, list[str]] = {}

        def cite(snippet_id: str, role: str) -> bool:
            """Return True only for evidence this directive has not already been shown."""
            if (snippet_id, role) in directive_roles:
                return False
            directive_roles.add((snippet_id, role))
            directive_snippets.append({"snippet_id": snippet_id, "role": role})
            return True

        for role_key, role in EVIDENCE_ROLES:
            forms: list[str] = []
            added = 0
            for row in report.get(role_key) or []:
                form = row.get("matched_form")
                if isinstance(form, str) and form.strip() and form not in forms and len(forms) < 6:
                    forms.append(form.strip())
                if added >= max_snippets_per_role:
                    continue
                snippet_id = add_snippet(row, role)
                if snippet_id and cite(snippet_id, role):
                    added += 1
            surface_forms[role] = forms
        for search in report.get("missing_endpoint_search") or []:
            if not search.get("located"):
                continue
            role = "missing_" + str(search.get("missing_role"))
            forms = []
            added = 0
            for row in search.get("evidence") or []:
                form = row.get("matched_form")
                if isinstance(form, str) and form.strip() and form not in forms and len(forms) < 6:
                    forms.append(form.strip())
                if added >= max_snippets_per_role:
                    continue
                snippet_id = add_snippet(row, role)
                if snippet_id and cite(snippet_id, role):
                    added += 1
            surface_forms[role] = forms
        subject_terms, subject_forms = _candidate_terms(task.get("subject_candidates"))
        object_terms, object_forms = _candidate_terms(task.get("object_candidates"))
        for side in ("subject", "object"):
            merged = list(dict.fromkeys(surface_forms.get(side, []) + (subject_forms if side == "subject" else object_forms)))
            surface_forms[side] = merged[:6]
        guidance = {}
        for key, limit in GUIDANCE_TEXT_CHARS.items():
            value = task.get(key)
            if isinstance(value, str) and value.strip():
                guidance[key] = value.strip()[:limit]
            elif isinstance(value, list) and value:
                guidance[key] = [str(item)[:limit] for item in value][:6]
        directives.append({
            "task_id": task["task_id"],
            "task_kind": task.get("task_kind") or "EXPERT_CATALOG_RELATION",
            "rule_id": task.get("rule_id"),
            "predicate": task.get("canonical_predicate"),
            "source_relation_id": task.get("source_relation_id"),
            "directionality": task.get("directionality"),
            "predicate_layer": task.get("predicate_layer"),
            "subject_types": list(task.get("schema_domain") or []),
            "object_types": list(task.get("schema_range") or []),
            "declared_subject_families": list(task.get("declared_subject_families") or []),
            "declared_object_families": list(task.get("declared_object_families") or []),
            "subject_expert_terms": subject_terms,
            "object_expert_terms": object_terms,
            "subject_surface_forms": surface_forms.get("subject", []),
            "object_surface_forms": surface_forms.get("object", []),
            "located_missing_surface_forms": (surface_forms.get("missing_subject", [])
                                              + surface_forms.get("missing_object", []))[:6],
            "task_status": task.get("task_status"),
            "evidence_status": report.get("evidence_status"),
            "missing_endpoint_roles": list(report.get("missing_endpoint_roles") or []),
            "table_or_figure_evidence": list(report.get("table_or_figure_evidence") or []),
            "located_evidence_rows": report.get("evidence_row_count"),
            "off_chunk_anchor_count": len(set(report.get("anchor_element_ids") or []) - set(allowed_element_ids)),
            "guidance": guidance,
            "expert_relation_guidance": [str(item)[:120] for item in (task.get("expert_relation_guidance") or [])][:8],
            "snippet_refs": directive_snippets,
            "is_document_fact": False,
        })
    return {
        "channel_version": KNOWLEDGE_CHANNEL_VERSION,
        "task_directives": directives,
        "evidence_snippets": snippets,
        "adjacent_citable_element_ids": sorted(row["element_id"] for row in snippets if not row["in_chunk"]),
        "channel_stats": {
            "tasks_in_scope": len(task_rows or []),
            "directives": len(directives),
            "directives_with_located_evidence": sum(1 for row in directives if row["snippet_refs"]),
            "directives_with_off_chunk_evidence": sum(1 for row in directives if row["off_chunk_anchor_count"]),
            "snippets": len(snippets),
            "snippets_in_chunk": sum(1 for row in snippets if row["in_chunk"]),
            "snippets_verbatim": sum(1 for row in snippets if row["verbatim"]),
            "snippets_dropped_by_cap": dropped_by_cap,
            "skipped_tasks": skipped,
            "skipped_task_ids": skipped_ids,
        },
    }


def sample_identity_channel_status(doc_id: str) -> str:
    """Gate: env switch (pilot_config.yaml is never rewritten) plus T02 register coverage."""
    if os.environ.get("P5_SAMPLE_IDENTITY_CHANNEL", "on").strip().lower() in SAMPLE_CHANNEL_OFF:
        return "DISABLED_BY_ENV"
    if doc_id not in SAMPLE_CHANNEL_DOCS:
        return "DOC_OUT_OF_T02_REGISTER_SCOPE"
    return "ENABLED"


def build_sample_identity_context(doc_id: str, allowed_element_ids: set[str]) -> tuple[dict | None, str]:
    """Build the sample-identity context for the units this request actually carries (P5-S02.7 T02).

    A missing channel is a recorded gap, not a silence: every non-OK outcome returns a status the ledger
    renders, so a run cannot claim sample-aware extraction on a chunk that received no identity context.
    """
    status = sample_identity_channel_status(doc_id)
    if status != "ENABLED":
        return None, status
    try:
        from pilot_science_object_context import sample_context_for_chunk
    except ImportError as exc:
        return None, f"IMPORT_FAILED:{type(exc).__name__}"
    try:
        channel = sample_context_for_chunk(doc_id, allowed_element_ids)
    except (OSError, RuntimeError, KeyError, ValueError, json.JSONDecodeError) as exc:
        return None, f"BUILD_FAILED:{type(exc).__name__}"
    if channel is None:
        return None, "SOURCE_IR_OR_BASELINE_UNAVAILABLE"
    return channel, "OK"


def sample_channel_citable_ids(channel: dict | None, doc_id: str) -> list[str]:
    """Only units whose verbatim text the channel carries, and only from this document.

    Body↔SI counterpart mentions describe a different document, so they stay context and never join the
    citation set.
    """
    if not channel:
        return []
    ids: set[str] = set()
    rows: list[dict] = []
    for entry in channel.get("sample_identity_register") or []:
        for field in SAMPLE_QUOTE_FIELDS:
            rows.extend(row for row in entry.get(field) or [] if isinstance(row, dict))
    for row in rows:
        foreign = row.get("document_id")
        if foreign and foreign != doc_id:
            continue
        if (row.get("quote") or "").strip() and row.get("element_id"):
            ids.add(str(row["element_id"]))
    return sorted(ids)


def attach_sample_identity_channel(channels: dict, doc_id: str, allowed_element_ids: set[str]) -> dict:
    """Attach the T02 sample-identity context for the units this request carries (P5-S02.7 T02).

    The status block is written whether or not a channel exists, so a ledger can distinguish "not built"
    from "built and empty".
    """
    channel, status = build_sample_identity_context(doc_id, allowed_element_ids)
    citable = sample_channel_citable_ids(channel, doc_id)
    channels["sample_identity_channel"] = {
        "version": SAMPLE_CHANNEL_VERSION,
        "status": status,
        "channel_stats": (channel or {}).get("channel_stats") or {},
        "citable_element_ids": citable,
    }
    if channel:
        channels["sample_identity_context"] = channel
        channels["sample_citable_element_ids"] = citable
    return channels


def knowledge_citation_ids(allowed_element_ids: set[str], channels: dict | None) -> set[str]:
    """Chunk elements plus the located-evidence elements whose verbatim text the request actually carries."""
    if not channels:
        return set(allowed_element_ids)
    return (set(allowed_element_ids) | set(channels.get("adjacent_citable_element_ids") or [])
            | set(channels.get("sample_citable_element_ids") or []))


def build_messages(doc: dict, profile: str, tasks: list[dict], units: list[dict], relations: list[dict], schema_version: str, profile_contract: dict | None = None, knowledge_channels: dict | None = None) -> list[ChatMessage]:
    system = f"""Structure only claims supported by the source units for schema {schema_version}; output is a candidate, not a scientific verdict.
Route/registry data are search hints, never paper facts. Preserve source terms; use expert mappings only when unambiguous. Otherwise retain the raw term and mark AMBIGUOUS or UNMAPPED_CANDIDATE; still structure supported facts.
Use only feature_templates_for_hits referenced by a route hint. Keep observations, evidence, author claims/hypotheses, limitations, alternatives, and model inferences distinct. For characterization, separate individual features from whole traces, and assignments from author interpretations.
Follow the supplied profile_contract context requirements and rules. Apply only the relation definitions and predicate domain/range contracts relevant to this routed profile and local source cues; registry relations are not paper facts.
Write canonical labels, explanations, and structured descriptions in English. Preserve surface_form exactly as reported and keep source quotations verbatim in their original language. Preserve reported values/units. Do not invent values, conditions, endpoints, assignments, or evidence strength. Every record/relation needs source_anchors; cite only supplied document/element IDs. Put verbatim excerpts in source_anchors[].quote.
Treat section titles, cited-reference titles, and background literature as attribution context: do not turn them into this paper's author claims unless the supplied text explicitly attributes the claim to this paper's authors. A routed term alone is not evidence that the paper reports that entity or result.
Use v0.4 common record fields: record_id, document_id, record_type, surface_form, canonical_label, vocabulary_ref, mapping_status, information_status, origin, provenance, fields, and source_anchors. provenance.schema_version must match the supplied Schema version. Use v0.4 relation fields: relation_id, document_id, subject_ref, predicate, object_ref, mapping_status, directionality, qualifiers, origin, information_status, and source_anchors. Every relation endpoint must resolve to a record_id in this response or be explicitly marked unresolved.
Return one JSON object, no Markdown, with this shape:
{{"document_id":string,"profile_id":string,"records":[{{"record_id":string,"document_id":string,"record_type":string,"surface_form":string|null,"canonical_label":string|null,"vocabulary_ref":object|null,"mapping_status":string,"information_status":string,"origin":string,"provenance":{{"schema_version":string}},"fields":object,"source_anchors":[{{"document_id":string,"element_id":string,"element_type":string,"page":integer|null,"locator":string|null,"quote":string|null}}]}}],"relations":[{{"relation_id":string,"document_id":string,"subject_ref":string,"predicate":string,"object_ref":string,"source_relation_ref":object|null,"mapping_status":string,"directionality":string,"qualifiers":object,"origin":string,"information_status":string,"source_anchors":[{{"document_id":string,"element_id":string,"element_type":string,"quote":string|null}}]}}],"unresolved":[object],"warnings":[string]}}. Use empty arrays when no supported facts exist."""
    if profile_contract is None:
        # Keep legacy trial builders stable; the new schema-driven contract is opt-in for P4.
        system = f"""Structure only claims supported by the source units for schema {schema_version}; output is a candidate, not a scientific verdict.
Route/registry data are search hints, never paper facts. Preserve source terms; use expert mappings only when unambiguous. Otherwise retain the raw term and mark AMBIGUOUS or UNMAPPED_CANDIDATE; still structure supported facts.
Use only feature_templates_for_hits referenced by a route hint. Keep observations, evidence, author claims/hypotheses, limitations, alternatives, and model inferences distinct. For characterization, separate individual features from whole traces, and assignments from author interpretations.
Preserve reported values/units. Do not invent values, conditions, endpoints, assignments, or evidence strength. Every record/relation needs source_anchors; cite only supplied document/element IDs. Add a short source_quote when available.
Return one JSON object, no Markdown, with this shape:
{{"document_id":string,"profile_id":string,"records":[{{"record_id":string,"record_type":string,"surface_form":string|null,"canonical_label":string|null,"vocabulary_ref":object|null,"mapping_status":string,"information_status":string,"origin":string,"fields":object,"source_anchors":[{{"document_id":string,"element_id":string,"element_type":string,"page":integer|null,"locator":string|null,"source_quote":string|null}}]}}],"relations":[{{"relation_id":string,"subject_ref":string,"predicate":string,"object_ref":string,"source_relation_ref":object|null,"mapping_status":string,"directionality":string,"qualifiers":object,"origin":string,"information_status":string,"source_anchors":[{{"document_id":string,"element_id":string}}]}}],"unresolved":[object],"warnings":[string]}}. Use empty arrays when no supported facts exist."""
    else:
        system = compile_system_prompt({"schema_metadata": {"version": schema_version}}, profile_contract)
    payload = {
        "document_context": {
            "document_id": doc["document_id"],
            "parent_document_id": doc.get("parent_document_id"),
            "source_file": doc.get("path"),
            "schema_version": schema_version,
            "profile_id": profile,
        },
        "route_hints_not_facts": [],
        "feature_templates_for_hits": [],
        "relation_candidates_not_facts": relations,
        "source_units": units,
    }
    if profile_contract is not None:
        payload["profile_contract"] = profile_contract
    if knowledge_channels and (knowledge_channels.get("task_directives") or knowledge_channels.get("evidence_snippets")):
        payload["expert_knowledge_task_directives_not_facts"] = knowledge_channels["task_directives"]
        payload["located_evidence_snippets_not_facts"] = knowledge_channels["evidence_snippets"]
        system += ("\nWork through expert_knowledge_task_directives_not_facts as the planned scientific questions for "
                   "this profile: for every directive either structure the requested entity/relation from the supplied "
                   "source units and located_evidence_snippets_not_facts, or file one unresolved entry naming that "
                   "task_id with reason EVIDENCE_NOT_IN_THIS_CHUNK, RELATION_ENDPOINT_NOT_REPORTED, or "
                   "RELATION_ENDPOINT_TYPE_NOT_ALLOWED. Never answer a directive from the directive itself. "
                   "located_evidence_snippets_not_facts are verbatim excerpts from this document, each with element_id, "
                   "page and locator; cite that element_id in source_anchors when a snippet supports a record or relation, "
                   "and set quote to the snippet text you relied on. A directive with evidence_status COMPLETE names both "
                   "endpoints as located but not as related: create the relation only if the source text states the "
                   "connection.")
    sample_context = (knowledge_channels or {}).get("sample_identity_context")
    if sample_context and sample_context.get("sample_identity_register"):
        payload["sample_identity_context_not_facts"] = sample_context
        system += ("\nsample_identity_context_not_facts lists sample identities this document reports for itself, each "
                   "with element_id and verbatim quote. Use it only to decide which sample a fact belongs to; it is "
                   "attribution context, not new source evidence and not an extra record. Bind a value, result or "
                   "characterization to the sample named in the same clause or the same table row. When one unit names "
                   "several samples and the clause pairing is not unique, do not pick one: keep the record and mark it "
                   "AMBIGUOUS, or file unresolved with reason AMBIGUOUS_SAMPLE_IDENTITY. When no unique sample identity "
                   "exists, file unresolved with reason SAMPLE_IDENTITY_NOT_STATED instead of borrowing a neighbouring "
                   "sample name. Reagents, solvents, templates, catalyst precursors, instrument models and carrier gases "
                   "are not experimental samples. When you use an off-chunk identity unit from this context, cite its "
                   "element_id in source_anchors in addition to the unit you structured, and set quote to the excerpt "
                   "supplied here.")
    templates = {}
    for task in tasks:
        compact_task = {key: value for key, value in task.items() if key != "feature_template"}
        template = task.get("feature_template")
        if isinstance(template, dict) and template.get("template_id"):
            template_id = template["template_id"]
            templates.setdefault(template_id, template)
            compact_task["feature_template_id"] = template_id
        payload["route_hints_not_facts"].append(compact_task)
    payload["feature_templates_for_hits"] = list(templates.values())
    lead = ("Answer every entry in expert_knowledge_task_directives_not_facts: structure the requested entity or relation "
            "from the supplied source units, using located_evidence_snippets_not_facts as citable source evidence, or file "
            "the gap in unresolved with that task_id. "
            if payload.get("expert_knowledge_task_directives_not_facts") else "")
    if payload.get("sample_identity_context_not_facts"):
        lead += ("Resolve the experimental sample for every record and relation against "
                 "sample_identity_context_not_facts, or state the gap in unresolved with "
                 "AMBIGUOUS_SAMPLE_IDENTITY / SAMPLE_IDENTITY_NOT_STATED. ")
    user = (lead + "Use the route hints to locate relevant content, then inspect the supplied neighboring source units. "
            "Return source-grounded structured records in the required JSON shape.\n\nINPUT:\n"
            + json.dumps(payload, ensure_ascii=False))
    return [ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)]


def measure_request(messages: list[ChatMessage], context_limit_chars: int) -> dict:
    """Measure prompt characters by component; counts are chars, not model tokens."""
    system_text = "".join(message.content for message in messages if message.role == "system")
    user_text = "".join(message.content for message in messages if message.role == "user")
    marker = "INPUT:\n"
    payload_text = user_text.split(marker, 1)[1] if marker in user_text else "{}"
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError:
        payload = {}
    document_context = payload.get("document_context", {})
    route_hints = payload.get("route_hints_not_facts", [])
    relation_hints = payload.get("relation_candidates_not_facts", [])
    feature_templates = payload.get("feature_templates_for_hits", [])
    source_units = payload.get("source_units", [])
    task_directives = payload.get("expert_knowledge_task_directives_not_facts", [])
    evidence_snippets = payload.get("located_evidence_snippets_not_facts", [])
    sample_context = payload.get("sample_identity_context_not_facts")
    component_chars = {
        "document_context_json_chars": len(json.dumps(document_context, ensure_ascii=False)),
        "route_hints_json_chars": len(json.dumps(route_hints, ensure_ascii=False)),
        "relation_hints_json_chars": len(json.dumps(relation_hints, ensure_ascii=False)),
        "hit_feature_templates_json_chars": len(json.dumps(feature_templates, ensure_ascii=False)),
        "source_units_json_chars": len(json.dumps(source_units, ensure_ascii=False)),
        "task_directives_json_chars": len(json.dumps(task_directives, ensure_ascii=False)) if task_directives else 0,
        "evidence_snippets_json_chars": len(json.dumps(evidence_snippets, ensure_ascii=False)) if evidence_snippets else 0,
        "sample_context_json_chars": len(json.dumps(sample_context, ensure_ascii=False)) if sample_context else 0,
    }
    payload_chars = len(payload_text)
    user_wrapper_chars = len(user_text) - payload_chars
    json_envelope_chars = max(0, payload_chars - sum(component_chars.values()))
    total_chars = sum(len(message.content) for message in messages)
    schema_markers = ("Return shape:", "with this shape:")
    schema_positions = [system_text.find(marker) for marker in schema_markers if system_text.find(marker) >= 0]
    schema_start = min(schema_positions) if schema_positions else -1
    source_budget_chars = sum(len(json.dumps(unit, ensure_ascii=False)) for unit in source_units)
    return {
        "measurement_unit": "characters",
        "system_message_chars": len(system_text),
        "schema_output_contract_chars": len(system_text[schema_start:]) if schema_start >= 0 else 0,
        "schema_yaml_injected_into_prompt": False,
        "document_context_json_chars": component_chars["document_context_json_chars"],
        "route_hints_json_chars": component_chars["route_hints_json_chars"],
        "relation_hints_json_chars": component_chars["relation_hints_json_chars"],
        "hit_feature_templates_json_chars": component_chars["hit_feature_templates_json_chars"],
        "task_directives_json_chars": component_chars["task_directives_json_chars"],
        "evidence_snippets_json_chars": component_chars["evidence_snippets_json_chars"],
        "sample_context_json_chars": component_chars["sample_context_json_chars"],
        "sample_context_injected": bool(sample_context),
        "knowledge_channel_chars": (component_chars["task_directives_json_chars"]
                                    + component_chars["evidence_snippets_json_chars"]),
        "knowledge_channel_injected": bool(task_directives or evidence_snippets),
        "context_budget_semantics": "context_budget_chars_used counts packed source units only; the knowledge "
                                    "channels and the sample-identity channel are additive and the budget is recorded, "
                                    "not enforced as a ceiling on scientific coverage (PI P5-S02.6 §3).",
        "source_context_text_chars": sum(len(unit.get("text", "")) for unit in source_units),
        "source_units_json_chars": component_chars["source_units_json_chars"],
        "context_budget_chars_used": source_budget_chars,
        "context_budget_limit_chars": context_limit_chars,
        "json_envelope_chars": json_envelope_chars,
        "user_wrapper_chars": user_wrapper_chars,
        "non_source_prompt_chars": total_chars - component_chars["source_units_json_chars"],
        "request_total_chars": total_chars,
    }


VALIDATION_SEMANTICS = {
    "VALID": "JSON/envelope, v0.4 common record/relation contract, local endpoint references, enum values and chunk-local source anchors passed. This is structural validation only; it does not establish scientific correctness or completeness.",
    "NEEDS_REVIEW": "A structural, reference, enum or source-anchor check failed; inspect validation_errors and source evidence.",
    "schema_validation": "v0.4 candidate-contract validation is executed by the isolated Pilot validator; it is not a production Schema validation.",
}


def _not_a_member(value, container) -> bool:
    """Container membership that treats an unhashable payload value as absent instead of raising."""
    try:
        return value not in container
    except TypeError:
        return True


def _ref_preview(value) -> str:
    return value if isinstance(value, str) else f"<{type(value).__name__}>"


# The Schema declares which anchor key carries the verbatim text; the pilot's own templates have used the
# other alias, so a repair must look at both rather than silently never fire.
ANCHOR_QUOTE_ALIASES = ("quote", "source_quote")
ANCHOR_IR_FIELDS = ("document_id", "element_type", "page", "locator")
ANCHOR_QUOTE_MIN_CHARS = 25  # below this a substring match is coincidence, not a citation


def schema_anchor_quote_field(schema: dict | None) -> str:
    contract = (schema or {}).get("pilot_payload_serialization_contract", {}) or {}
    return str(contract.get("source_anchor_quote_field") or "quote")


def normalize_source_anchors(payload: dict, anchor_index: dict[str, dict], allowed_element_ids: set[str],
                             quote_field: str | None = None) -> list[str]:
    """Complete an anchor's page / locator / element_type / document_id from the Document IR. P5-S02.6 U9a.

    One implementation for both stages, because the two used to disagree: the strict Validator never reads
    page or locator, so a first-pass run wrote 3-key anchors and a recovered run wrote 5-key anchors for the
    same kind of citation, and nothing downstream could tell an IR-backed position from an absent one.

    Rules, in order of how badly they would hurt if broken:
    * Values come only from `anchor_index`, which callers build from the IR. With no IR entry nothing is
      written, so a page or locator can never be manufactured for an unresolved citation.
    * An invented element_id is rewritten only when its verbatim quote (>= ANCHOR_QUOTE_MIN_CHARS) matches
      exactly one of the chunk's own units; ambiguous or absent quotes are left for the re-ask.
    * Scientific content is untouched: no field, value, unit, surface form, or relation endpoint is edited.

    Returns repair tags, which the caller must persist -- a silent repair would look like the model got it
    right.
    """
    repairs: list[str] = []
    text_by_element = {element_id: (anchor_index.get(element_id) or {}).get("text", "")
                       for element_id in allowed_element_ids}
    declared = quote_field or ANCHOR_QUOTE_ALIASES[0]
    quote_keys: list[str] = []
    for key in [declared, *ANCHOR_QUOTE_ALIASES]:
        if key not in quote_keys:
            quote_keys.append(key)

    def entry_for(element_id):
        return anchor_index.get(element_id) if isinstance(element_id, str) else None

    def fix(container: dict, label: str) -> None:
        anchors = container.get("source_anchors")
        if not isinstance(anchors, list):
            return
        for position, anchor in enumerate(anchors):
            if not isinstance(anchor, dict):
                continue
            tag = f"{label}.source_anchors[{position}]"
            element_id = anchor.get("element_id")
            entry = entry_for(element_id)
            if entry is None:
                for key in quote_keys:
                    quoted = anchor.get(key)
                    if not isinstance(quoted, str) or len(quoted.strip()) < ANCHOR_QUOTE_MIN_CHARS:
                        continue
                    matches = [candidate for candidate, text in text_by_element.items()
                               if quoted.strip() in (text or "")]
                    if len(matches) == 1:
                        entry = entry_for(matches[0])
                        anchor["element_id"] = matches[0]
                        repairs.append(f"{tag}.element_id_resolved_by_verbatim_quote")
                    break
            if entry is not None:
                reference = entry.get("source_anchor") or {}
                for field in ANCHOR_IR_FIELDS:
                    if field == "document_id":
                        wanted = entry.get("document_id") or reference.get("document_id")
                    elif field == "page":
                        wanted = reference.get("page", entry.get("page"))
                    else:
                        wanted = reference.get(field)
                    if wanted is not None and anchor.get(field) != wanted:
                        anchor[field] = wanted
                        repairs.append(f"{tag}.{field}_from_ir")
            elif isinstance(element_id, str) and element_id not in allowed_element_ids:
                repairs.append(f"{tag}.element_id_unresolvable_left_for_reask")

    for index, record in enumerate(payload.get("records", []) or []):
        if isinstance(record, dict):
            fix(record, f"record[{index}]")
    for index, relation in enumerate(payload.get("relations", []) or []):
        if isinstance(relation, dict):
            fix(relation, f"relation[{index}]")
    return repairs


def anchor_index_from_ir(ir: dict) -> dict[str, dict]:
    """The only permitted source of evidence positions: element_id -> IR element (with its source_anchor)."""
    return {element["element_id"]: element for element in (ir or {}).get("elements", []) if element.get("element_id")}


def validate_payload(data: dict, allowed_element_ids: set[str], doc_id: str, profile: str, schema: dict) -> list[str]:
    errors = []
    enums = schema.get("enums", {})
    mapping_values = set(enums.get("MappingStatus", []))
    relation_fields = schema.get("relation_record", {}).get("fields", {})
    relation_mapping_values = set(relation_fields.get("mapping_status", {}).get("values", []))
    directionality_values = set(relation_fields.get("directionality", {}).get("values", []))
    info_values = set(enums.get("InformationStatus", []))
    origin_values = set(enums.get("Origin", []))
    record_types = set(schema.get("_profile_record_types", {}).get(profile, schema.get("_supported_record_types", schema.get("record_types", {}))))
    record_type_definitions = schema.get("_compiled_record_types", schema.get("record_types", {}))
    declared_record_types = set(record_type_definitions)
    predicate_specs = {row.get("id"): row for row in schema.get("canonical_predicates", []) if isinstance(row, dict)}
    predicate_values = set(predicate_specs)
    payload_contract = schema.get("pilot_payload_serialization_contract", {})
    required_record_fields = set(payload_contract.get("record_layout", {}).get("required_record_fields", []))
    required_relation_fields = set(payload_contract.get("relation_layout", {}).get("required_fields", []))

    def has_path(value: dict, dotted_path: str) -> bool:
        current = value
        for part in dotted_path.split("."):
            if not isinstance(current, dict) or part not in current:
                return False
            current = current[part]
        return True

    def validate_typed_value(value, spec, path: str, errors: list[str]) -> None:
        if not isinstance(spec, dict):
            return
        if value is None and spec.get("nullable"):
            return
        declared_type = spec.get("type")
        if declared_type == "enum" and value not in set(spec.get("values", [])):
            errors.append(f"{path}_invalid_enum_value:{value}")
        elif declared_type == "string" and not isinstance(value, str):
            errors.append(f"{path}_must_be_string")
        elif declared_type == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
            errors.append(f"{path}_must_be_integer")
        elif declared_type == "number" and (not isinstance(value, (int, float)) or isinstance(value, bool)):
            errors.append(f"{path}_must_be_number")
        elif declared_type == "bool" and not isinstance(value, bool):
            errors.append(f"{path}_must_be_boolean")
        elif declared_type == "array":
            if not isinstance(value, list):
                errors.append(f"{path}_must_be_array")
            elif isinstance(spec.get("item"), dict):
                for item_index, item in enumerate(value):
                    validate_typed_value(item, spec["item"], f"{path}[{item_index}]", errors)
        elif declared_type == "object" and not isinstance(value, dict):
            errors.append(f"{path}_must_be_object")

    record_ids = set()
    record_type_by_id = {}
    if data.get("document_id") != doc_id:
        errors.append("document_id_mismatch")
    if data.get("profile_id") != profile:
        errors.append("profile_id_mismatch")
    for section in ("records", "relations", "unresolved", "warnings"):
        if not isinstance(data.get(section), list):
            errors.append(f"{section}_must_be_array")
    records = data.get("records", []) if isinstance(data.get("records"), list) else []
    relations = data.get("relations", []) if isinstance(data.get("relations"), list) else []
    for record_index, record in enumerate(records):
        if not isinstance(record, dict):
            errors.append(f"record[{record_index}]_must_be_object")
            continue
        for field in required_record_fields or {"record_id", "document_id", "record_type", "information_status", "origin", "source_anchors"}:
            if not has_path(record, field):
                errors.append(f"record[{record_index}]_missing_{field}")
        record_id = record.get("record_id")
        if isinstance(record_id, str):
            if record_id in record_ids:
                errors.append(f"duplicate_record_id:{record_id}")
            record_ids.add(record_id)
            record_type_by_id[record_id] = record.get("record_type")
        if record.get("document_id") != doc_id:
            errors.append(f"record[{record_index}]_document_mismatch")
        if _not_a_member(record.get("record_type"), record_types):
            errors.append(f"record[{record_index}]_unknown_record_type:{_ref_preview(record.get('record_type'))}")
        if _not_a_member(record.get("mapping_status", "NOT_APPLICABLE"), mapping_values):
            errors.append(f"record[{record_index}]_invalid_mapping_status")
        if _not_a_member(record.get("information_status"), info_values):
            errors.append(f"record[{record_index}]_invalid_information_status")
        if _not_a_member(record.get("origin"), origin_values):
            errors.append(f"record[{record_index}]_invalid_origin")
        if record.get("mapping_status") == "UNMAPPED_CANDIDATE" and not record.get("surface_form"):
            errors.append(f"record[{record_index}]_unmapped_candidate_missing_surface_form")
        provenance = record.get("provenance")
        if not isinstance(provenance, dict) or not provenance.get("schema_version"):
            errors.append(f"record[{record_index}]_missing_provenance_schema_version")
        elif provenance.get("schema_version") != schema.get("schema_metadata", {}).get("version"):
            errors.append(f"record[{record_index}]_provenance_schema_version_mismatch")
        if not isinstance(record.get("fields"), dict):
            errors.append(f"record[{record_index}]_fields_must_be_object")
        elif not _not_a_member(record.get("record_type"), declared_record_types):
            declaration = record_type_definitions.get(record.get("record_type"), {}).get("fields", [])
            allowed_fields = set(declaration) if isinstance(declaration, list) else set(declaration) if isinstance(declaration, dict) else set()
            unknown_fields = set(record["fields"]) - allowed_fields if allowed_fields else set()
            if unknown_fields:
                errors.append(f"record[{record_index}]_fields_not_in_schema:{','.join(sorted(unknown_fields))}")
            if isinstance(declaration, dict):
                required_fields = set(record_type_definitions.get(record.get("record_type"), {}).get("required", [])) & allowed_fields
                for required_field in sorted(required_fields - set(record["fields"])):
                    errors.append(f"record[{record_index}]_missing_typed_field:{required_field}")
                for field_name, field_value in record["fields"].items():
                    if field_name in declaration:
                        validate_typed_value(field_value, declaration[field_name], f"record[{record_index}]_field_{field_name}", errors)
        anchors = record.get("source_anchors", [])
        if not isinstance(anchors, list) or not anchors:
            errors.append(f"record[{record_index}]_missing_source_anchor")
            anchors = []
        for anchor in anchors:
            if not isinstance(anchor, dict):
                errors.append(f"record[{record_index}]_anchor_must_be_object")
                continue
            if anchor.get("document_id") != doc_id:
                errors.append(f"record[{record_index}]_anchor_document_mismatch")
            if _not_a_member(anchor.get("element_id"), allowed_element_ids):
                errors.append(f"record[{record_index}]_unknown_element_id:{_ref_preview(anchor.get('element_id'))}")
            if not anchor.get("element_type"):
                errors.append(f"record[{record_index}]_anchor_missing_element_type")
            elif anchor.get("element_type") not in schema.get("source_anchor", {}).get("fields", {}).get("element_type", {}).get("values", []):
                errors.append(f"record[{record_index}]_anchor_invalid_element_type")
    for relation_index, relation in enumerate(relations):
        if not isinstance(relation, dict):
            errors.append(f"relation[{relation_index}]_must_be_object")
            continue
        for field in required_relation_fields or {"relation_id", "document_id", "subject_ref", "predicate", "object_ref", "origin", "information_status", "source_anchors"}:
            if field not in relation:
                errors.append(f"relation[{relation_index}]_missing_{field}")
        if relation.get("document_id") != doc_id:
            errors.append(f"relation[{relation_index}]_document_mismatch")
        if _not_a_member(relation.get("subject_ref"), record_ids):
            errors.append(f"relation[{relation_index}]_unresolved_subject:{_ref_preview(relation.get('subject_ref'))}")
        if _not_a_member(relation.get("object_ref"), record_ids) and relation.get("mapping_status") != "UNRESOLVED_EXTERNAL_TARGET":
            errors.append(f"relation[{relation_index}]_unresolved_object:{_ref_preview(relation.get('object_ref'))}")
        if _not_a_member(relation.get("predicate"), predicate_values):
            errors.append(f"relation[{relation_index}]_unknown_predicate:{_ref_preview(relation.get('predicate'))}")
        else:
            predicate_spec = predicate_specs[relation.get("predicate")]
            if predicate_spec.get("layer") != "document_instance":
                errors.append(f"relation[{relation_index}]_registry_only_predicate_not_document_fact:{relation.get('predicate')}")
            for endpoint_key, type_key, range_key in (("subject_ref", "domain", "domain"), ("object_ref", "range", "range")):
                endpoint_id = relation.get(endpoint_key)
                endpoint_type = record_type_by_id.get(endpoint_id) if isinstance(endpoint_id, str) else None
                if isinstance(endpoint_type, str):
                    permitted_types = set(str(predicate_spec.get(range_key, "")).split("|"))
                    if endpoint_type not in permitted_types:
                        errors.append(f"relation[{relation_index}]_{type_key}_type_mismatch:{endpoint_type}:{relation.get('predicate')}")
        if _not_a_member(relation.get("mapping_status"), relation_mapping_values):
            errors.append(f"relation[{relation_index}]_invalid_mapping_status")
        if _not_a_member(relation.get("directionality"), directionality_values):
            errors.append(f"relation[{relation_index}]_invalid_directionality")
        if _not_a_member(relation.get("information_status"), info_values):
            errors.append(f"relation[{relation_index}]_invalid_information_status")
        if _not_a_member(relation.get("origin"), origin_values):
            errors.append(f"relation[{relation_index}]_invalid_origin")
        anchors = relation.get("source_anchors", [])
        if not isinstance(anchors, list) or not anchors:
            errors.append(f"relation[{relation_index}]_missing_source_anchor")
            anchors = []
        for anchor in anchors:
            if not isinstance(anchor, dict):
                errors.append(f"relation[{relation_index}]_anchor_must_be_object")
                continue
            if anchor.get("document_id", doc_id) != doc_id:
                errors.append(f"relation[{relation_index}]_anchor_document_mismatch")
            if _not_a_member(anchor.get("element_id"), allowed_element_ids):
                errors.append(f"relation[{relation_index}]_unknown_element_id:{_ref_preview(anchor.get('element_id'))}")
            if not anchor.get("element_type"):
                errors.append(f"relation[{relation_index}]_anchor_missing_element_type")
            elif anchor.get("element_type") not in schema.get("source_anchor", {}).get("fields", {}).get("element_type", {}).get("values", []):
                errors.append(f"relation[{relation_index}]_anchor_invalid_element_type")
    return errors


def profile_record_type_contract(profile: str, schema: dict) -> list[str]:
    return sorted(schema.get("_profile_record_types", {}).get(profile, []))
    return errors


def run_extraction(cfg: dict, document_filter: str | None = None, max_chunks: int | None = None, resume_run_id: str | None = None,
                   scope_filter: set[tuple[str, str]] | None = None) -> dict:
    key_name = cfg["llm"].get("api_key_env", "LLM_API_KEY")
    api_key = os.environ.get(key_name, "")
    if not api_key:
        raise RuntimeError(f"Missing credential: configure {key_name} in the local process environment. The key is never written to files or logs.")
    api_base = os.environ.get(cfg["llm"].get("api_base_env", "LLM_API_BASE"), cfg["llm"]["default_api_base"])
    model = os.environ.get(cfg["llm"].get("model_env", "LLM_MODEL"), cfg["llm"]["default_model"])
    max_tokens = cfg["llm"].get("max_tokens", 6000)
    service = PilotLLMClient(
        model=model, api_base=api_base, api_key=api_key,
        temperature=cfg["llm"].get("temperature", 0.1), max_tokens=max_tokens,
        timeout_seconds=cfg["llm"].get("request_timeout_seconds", 600),
    )
    schema, runtime, terms, by_ref, crosswalk = load_prompt_material(cfg)
    wanted = {item.strip() for item in str(document_filter or "").split(",") if item.strip()}
    prep = read_json(PILOT_ROOT / cfg["output_dir"] / "preprocessing_manifest.json")
    if wanted:
        unknown = wanted - {item.get("document_id") for item in prep.get("documents", [])}
        if unknown:
            raise RuntimeError(f"Unknown document ids in filter: {sorted(unknown)}")
    route_manifest = read_json(PILOT_ROOT / cfg["output_dir"] / "route_plan_manifest.json")
    route_rows = {row["document_id"]: row for row in route_manifest["plans"]}
    crosswalk_by_source = {row["source_id"]: row for row in crosswalk}
    alias_index = build_endpoint_alias_index(schema, terms)
    declared_record_types = set(schema.get("_compiled_record_types") or schema.get("record_types") or {})
    profile_type_requests = schema.get("_profile_record_types", {})
    skipped_profiles: list[dict] = []
    scope_pairs_seen: set[tuple[str, str]] = set()
    run_id = resume_run_id or datetime.now(timezone.utc).strftime("llm_run_%Y%m%dT%H%M%SZ")
    run_root = PILOT_ROOT / cfg["output_dir"] / "llm_extractions" / run_id
    max_chars = cfg["llm"].get("max_context_chars_per_call", 14000)
    max_retries = cfg["llm"].get("max_retries", 2)
    results = []
    total_calls = total_prompt_tokens = total_completion_tokens = 0
    chunks_processed = 0
    run_ledger = {key: 0 for key in CHUNK_STATUSES}
    run_ledger["planned"] = 0

    for doc in prep.get("documents", []):
        if wanted and doc.get("document_id") not in wanted:
            continue
        if doc.get("status") != "PASS":
            results.append({"document_id": doc["document_id"], "status": "SKIPPED_PREPROCESS_FAILED"})
            continue
        route_row = route_rows.get(doc["document_id"], {})
        route_path = PILOT_ROOT / route_row["route_plan_path"] if route_row.get("route_plan_path") else None
        if not route_path or not route_path.exists():
            results.append({"document_id": doc["document_id"], "status": "FAILED_ROUTE_PLAN_MISSING"})
            continue
        plan = read_json(route_path)
        ir = read_json(PILOT_ROOT / doc["document_ir"])
        ir_anchor_index = anchor_index_from_ir(ir)
        contexts = build_profile_contexts(doc, plan, ir, by_ref, cfg)
        contexts, seen = filter_profiles_to_scope(contexts, doc["document_id"], scope_filter)
        scope_pairs_seen.update(seen)
        doc_stats = {"document_id": doc["document_id"], "parent_document_id": doc.get("parent_document_id"), "status": "PASS",
                     "profile_results": [], "skipped_profiles": []}
        planned_rel: list[str] = []
        status_by_key: dict[str, str] = {}
        jobs = []
        for profile, profile_payload in contexts.items():
            profile_task_rows = [row for row in plan.get("extraction_task_plan", {}).get("extraction_tasks", [])
                                 if row.get("profile_id") == profile]
            plan_for_profile = {**plan, "extraction_task_plan": {**plan.get("extraction_task_plan", {}),
                                                                "extraction_tasks": profile_task_rows}}
            chunks = make_chunks(profile_payload, max_chars)
            undeclared_types = sorted(set(profile_type_requests.get(profile, [])) - declared_record_types)
            if undeclared_types:
                # The runtime profile asks for record types the frozen Schema v0.4 does not declare.
                # compile_profile_contract would abort the whole batch, so skip this profile and keep
                # the gap visible instead of editing the Schema or trimming the expert request.
                skipped = {
                    "document_id": doc["document_id"], "profile_id": profile,
                    "status": "PROFILE_CONTRACT_NOT_IN_SCHEMA",
                    "undeclared_record_types": undeclared_types,
                    "planned_chunks": len(chunks),
                    "planned_tasks": len(profile_task_rows),
                    "chunks": [f"{profile}/chunk_{index:03d}.json" for index in range(1, len(chunks) + 1)],
                    "disposition": "No LLM call was made for this profile. The Schema was not modified and the "
                                   "expert record-type request was not trimmed; the profile is unresolved, not absent.",
                }
                skipped_profiles.append(skipped)
                doc_stats["skipped_profiles"].append(skipped)
                continue
            for chunk_index, units in enumerate(chunks, start=1):
                rel_key = f"{profile}/chunk_{chunk_index:03d}.json"
                planned_rel.append(rel_key)
                if max_chunks is not None and chunks_processed >= max_chunks:
                    continue
                chunks_processed += 1
                allowed_ids = {unit["element_id"] for unit in units}
                # Route tasks are filtered to those whose evidence context intersects this chunk.
                tasks = filter_route_tasks_for_chunk(profile_payload["route_tasks"], allowed_ids)
                local_hit_ids = {
                    mention.get("hit_id") for route in profile_payload["route_tasks"]
                    for mention in route.get("mentions", [])
                    if mention.get("hit_id") and (mention.get("source_anchor") or {}).get("element_id") in allowed_ids
                }
                relations = compact_relation_candidates(profile_payload["relation_candidates"], allowed_ids, local_hit_ids)
                full_evidence = locate_document_evidence(plan_for_profile, ir, chunk_element_ids=allowed_ids,
                                                         alias_index=alias_index)
                evidence = compact_evidence_report(full_evidence)
                channels = build_knowledge_channels(profile_task_rows, full_evidence, allowed_ids, ir_anchor_index)
                attach_sample_identity_channel(channels, doc["document_id"], allowed_ids)
                profile_contract = compile_profile_contract(
                    schema=schema, runtime=runtime, profile=profile, tasks=tasks,
                    relations=relations, term_index=by_ref, crosswalk=crosswalk,
                )
                prompt_contract = {key: value for key, value in profile_contract.items() if key != "blocked_predicates"}
                messages = build_messages(doc, profile, tasks, units, relations, schema["schema_metadata"]["version"],
                                          prompt_contract, channels)
                citable_ids = knowledge_citation_ids(allowed_ids, channels)
                out_path = run_root / doc["document_id"] / profile / f"chunk_{chunk_index:03d}.json"
                if out_path.exists():
                    try:
                        existing = read_json(out_path)
                        if existing.get("status") != "LLM_CALL_FAILED":
                            existing_status = existing.get("status", "NEEDS_REVIEW")
                            status_by_key[rel_key] = existing_status
                            doc_stats["profile_results"].append({
                                "chunk_key": rel_key,
                                "profile_id": profile, "chunk_id": f"{chunk_index:03d}", "status": existing_status,
                                "records": len(existing.get("records", [])), "relations": len(existing.get("relations", [])),
                                "validation_errors": len(existing.get("validation_errors", [])), "output": str(out_path.relative_to(PILOT_ROOT)),
                                "usage": existing.get("usage", {"prompt_tokens": 0, "completion_tokens": 0}), "call_count": existing.get("call_count", 1),
                                "request_metrics": existing.get("request_metrics", {"measurement_status": "LEGACY_NOT_RECORDED"}),
                                "knowledge_channel_stats": (existing.get("knowledge_channels") or {}).get("channel_stats")
                                                           or {"ABSENT_IN_REUSED_ARTIFACT": True},
                                "sample_identity_channel": (existing.get("knowledge_channels") or {}).get("sample_identity_channel")
                                                           or {"status": "ABSENT_IN_REUSED_ARTIFACT"},
                                "evidence_localization": existing.get("evidence_localization", evidence),
                            })
                            continue
                    except (OSError, json.JSONDecodeError):
                        pass
                jobs.append((profile, chunk_index, len(chunks), units, allowed_ids, messages, out_path, rel_key,
                             evidence, channels, citable_ids))

        def process_job(job):
            profile, chunk_index, chunk_total, units, allowed_ids, messages, out_path, rel_key, evidence, channels, citable_ids = job
            print(f"[LLM] {doc['document_id']} profile={profile} chunk={chunk_index}/{chunk_total}", flush=True)
            error = None
            data = None
            usage = {"prompt_tokens": 0, "completion_tokens": 0}
            call_count = 0
            attempts = []
            request_metrics = measure_request(messages, max_chars)
            for attempt in range(1, max_retries + 2):
                started = time.perf_counter()
                response_usage = {}
                response_finish_reason = None
                try:
                    call_count += 1
                    response = service.chat(messages, response_format={"type": "json_object"})
                    response_usage = response.usage or {}
                    response_finish_reason = response.finish_reason
                    usage = {key: response_usage.get(key) or 0 for key in ("prompt_tokens", "completion_tokens")}
                    data = json.loads(response.content)
                    error = None
                    attempts.append({"attempt": attempt, "elapsed_ms": int((time.perf_counter() - started) * 1000),
                                     "finish_reason": response.finish_reason, "prompt_tokens": response_usage.get("prompt_tokens"),
                                     "completion_tokens": response_usage.get("completion_tokens"), "error_type": None})
                    break
                except Exception as exc:
                    # Do not serialize exception data that could echo request secrets.
                    safe_message = str(exc).replace(api_key, "[REDACTED]")
                    error = f"{type(exc).__name__}: {safe_message[:500]}"
                    exc_usage = getattr(exc, "response_usage", {}) or {}
                    if not exc_usage:
                        exc_usage = response_usage
                    attempts.append({"attempt": attempt, "elapsed_ms": int((time.perf_counter() - started) * 1000),
                                     "finish_reason": getattr(exc, "response_finish_reason", response_finish_reason),
                                     "prompt_tokens": exc_usage.get("prompt_tokens"), "completion_tokens": exc_usage.get("completion_tokens"),
                                     "error_type": type(exc).__name__})
                    if exc_usage:
                        usage = {key: exc_usage.get(key) or 0 for key in ("prompt_tokens", "completion_tokens")}
                    if isinstance(exc, LLMOutputTruncated):
                        break
                    if attempt <= max_retries:
                        time.sleep(min(2 ** attempt, 8))
            if data is None:
                result = {
                    "document_id": doc["document_id"], "parent_document_id": doc.get("parent_document_id"),
                    "profile_id": profile, "chunk_id": f"{chunk_index:03d}",
                    "schema_version": schema["schema_metadata"]["version"], "runtime_registry_version": runtime["runtime_registry"]["version"],
                    "model": model, "status": "LLM_CALL_FAILED", "error": error,
                    "source_element_ids": sorted(allowed_ids), "records": [], "relations": [], "unresolved": [], "warnings": [],
                    "usage": usage,
                    "basic_validation_status": "NOT_RUN", "schema_validation_status": "NOT_RUN",
                    "anchor_normalization": {"source": "document_ir", "quote_field": schema_anchor_quote_field(schema),
                                             "repair_count": 0, "repairs": []},
                    "validation_scope": VALIDATION_SEMANTICS,
                }
            else:
                anchor_repairs = (normalize_source_anchors(data, ir_anchor_index, citable_ids,
                                                           schema_anchor_quote_field(schema))
                                  if isinstance(data, dict) else [])
                validation_errors = validate_payload(data, citable_ids, doc["document_id"], profile, schema)
                result = {
                    "document_id": doc["document_id"], "parent_document_id": doc.get("parent_document_id"),
                    "profile_id": profile, "chunk_id": f"{chunk_index:03d}",
                    "schema_version": schema["schema_metadata"]["version"], "runtime_registry_version": runtime["runtime_registry"]["version"],
                    "model": model, "status": "VALID" if not validation_errors else "NEEDS_REVIEW",
                    "validation_errors": validation_errors,
                    # Loud, not silent: a reader must be able to tell "the model cited a position" from
                    # "the IR supplied it", and the repair list must be present even when it is empty.
                    "anchor_normalization": {
                        "source": "document_ir", "quote_field": schema_anchor_quote_field(schema),
                        "anchors": sum(len((item or {}).get("source_anchors") or [])
                                       for key in ("records", "relations") for item in (data.get(key) or [])
                                       if isinstance(item, dict)),
                        "repair_count": len(anchor_repairs), "repairs": anchor_repairs[:60],
                        "repairs_truncated": len(anchor_repairs) > 60,
                    },
                    "source_element_ids": sorted(allowed_ids),
                    "records": data.get("records", []) if isinstance(data.get("records"), list) else [],
                    "relations": data.get("relations", []) if isinstance(data.get("relations"), list) else [],
                    "unresolved": data.get("unresolved", []) if isinstance(data.get("unresolved"), list) else [],
                    "warnings": data.get("warnings", []) if isinstance(data.get("warnings"), list) else [],
                    "usage": usage,
                    "basic_validation_status": "PASS" if not any("anchor" in error or "element_id" in error for error in validation_errors) else "FAIL",
                    "schema_validation_status": "PASS" if not validation_errors else "FAIL",
                    "schema_validation_kind": "V0_4_CANDIDATE_CONTRACT_STRUCTURAL_ONLY",
                    "validation_scope": VALIDATION_SEMANTICS,
                }
            request_metrics.update({
                "measurement_status": "RECORDED", "attempt_count": call_count,
                "retry_count": max(0, call_count - 1), "attempts": attempts,
                "prompt_tokens_observed": sum(a["prompt_tokens"] for a in attempts if isinstance(a.get("prompt_tokens"), int)),
                "completion_tokens_observed": sum(a["completion_tokens"] for a in attempts if isinstance(a.get("completion_tokens"), int)),
                "token_usage_complete": all(isinstance(a.get("prompt_tokens"), int) and isinstance(a.get("completion_tokens"), int) for a in attempts),
                "elapsed_ms_total": sum(a["elapsed_ms"] for a in attempts),
                "chunk_wall_elapsed_ms": sum(a["elapsed_ms"] for a in attempts),
                "error_types": [a["error_type"] for a in attempts if a.get("error_type")],
            })
            result["request_metrics"] = request_metrics
            result["evidence_localization"] = evidence
            result["knowledge_channels"] = channels
            result["citable_element_ids"] = sorted(citable_ids)
            result["source_units"] = [{"element_id": unit["element_id"], "page": unit.get("page"), "locator": unit.get("locator"), "text": unit.get("text", "")} for unit in units]
            result["call_count"] = call_count
            write_json(out_path, result)
            status_by_key[rel_key] = result["status"]
            summary = {"chunk_key": rel_key, "profile_id": profile, "chunk_id": f"{chunk_index:03d}", "status": result["status"], "records": len(result["records"]), "relations": len(result["relations"]), "validation_errors": len(result.get("validation_errors", [])), "output": str(out_path.relative_to(PILOT_ROOT)), "usage": usage, "call_count": call_count, "request_metrics": request_metrics, "error": result.get("error"), "evidence_localization": evidence, "knowledge_channel_stats": channels.get("channel_stats", {}), "sample_identity_channel": channels.get("sample_identity_channel", {})}
            print(f"[LLM DONE] {doc['document_id']} {profile} chunk={chunk_index} status={result['status']} records={len(result['records'])}", flush=True)
            return summary

        max_workers = int(cfg["llm"].get("max_concurrent_requests", 3))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(process_job, job) for job in jobs]
            for future in as_completed(futures):
                doc_stats["profile_results"].append(future.result())
        doc_stats["profile_results"].sort(key=lambda row: (row["profile_id"], row["chunk_id"]))
        total_calls += sum(row["call_count"] for row in doc_stats["profile_results"])
        total_prompt_tokens += sum(
            row.get("request_metrics", {}).get("prompt_tokens_observed", row["usage"].get("prompt_tokens", 0))
            for row in doc_stats["profile_results"]
        )
        total_completion_tokens += sum(
            row.get("request_metrics", {}).get("completion_tokens_observed", row["usage"].get("completion_tokens", 0))
            for row in doc_stats["profile_results"]
        )
        doc_ledger = chunk_ledger([status_by_key.get(key, "NOT_RUN") for key in planned_rel])
        for key, value in doc_ledger.items():
            run_ledger[key] = run_ledger.get(key, 0) + value
        doc_stats["chunk_ledger"] = doc_ledger
        doc_stats["status"] = document_status(doc_ledger)
        results.append(doc_stats)

    metric_rows = [row.get("request_metrics", {}) for document in results for row in document.get("profile_results", [])]
    measured_rows = [row for row in metric_rows if row.get("measurement_status") == "RECORDED"]
    evidence_rows = [row["evidence_localization"] for document in results for row in document.get("profile_results", [])
                     if row.get("evidence_localization")]
    evidence_status_totals: dict[str, int] = {}
    for report in evidence_rows:
        for status_key, count in report.get("status_counts", {}).items():
            evidence_status_totals[status_key] = evidence_status_totals.get(status_key, 0) + count
    summary_rows = [row for document in results for row in document.get("profile_results", [])]
    channel_rows = [row.get("knowledge_channel_stats") or {} for row in summary_rows]
    measured_channel_rows = [row for row in channel_rows if "directives" in row]
    knowledge_channel_summary = {
        "channel_version": KNOWLEDGE_CHANNEL_VERSION,
        "chunks_total": len(summary_rows),
        "chunks_with_channel_stats": len(measured_channel_rows),
        "chunks_without_channel_stats": len(summary_rows) - len(measured_channel_rows),
        "task_directives_injected": sum(row.get("directives", 0) for row in measured_channel_rows),
        "directives_with_located_evidence": sum(row.get("directives_with_located_evidence", 0) for row in measured_channel_rows),
        "directives_with_off_chunk_evidence": sum(row.get("directives_with_off_chunk_evidence", 0) for row in measured_channel_rows),
        "evidence_snippets_injected": sum(row.get("snippets", 0) for row in measured_channel_rows),
        "snippets_in_chunk": sum(row.get("snippets_in_chunk", 0) for row in measured_channel_rows),
        "snippets_verbatim": sum(row.get("snippets_verbatim", 0) for row in measured_channel_rows),
        "snippets_dropped_by_cap": sum(row.get("snippets_dropped_by_cap", 0) for row in measured_channel_rows),
        "prompt_eligible_tasks_not_sent": sum((row.get("skipped_tasks") or {}).get("not_relevant_to_chunk", 0)
                                              for row in measured_channel_rows),
        "knowledge_channel_chars_sum": sum(row.get("knowledge_channel_chars", 0) for row in measured_rows),
        "evidence_provenance": "Counts are recomputed from the chunk artifacts' knowledge_channels block, which is the "
                               "payload that was serialized into the request; a chunk that was planned but not called "
                               "has no artifact and is counted in chunks_without_channel_stats.",
    }
    sample_channel_rows = [row.get("sample_identity_channel") or {} for row in summary_rows]
    sample_stats_rows = [row.get("channel_stats") or {} for row in sample_channel_rows]
    sample_status_counts: dict[str, int] = {}
    for row in sample_channel_rows:
        key = str(row.get("status") or "NOT_RECORDED")
        sample_status_counts[key] = sample_status_counts.get(key, 0) + 1
    sample_identity_summary = {
        "channel_version": SAMPLE_CHANNEL_VERSION,
        "chunks_total": len(summary_rows),
        "status_counts": dict(sorted(sample_status_counts.items())),
        "chunks_where_request_carried_context": sum(1 for row in measured_rows if row.get("sample_context_injected")),
        "sample_context_json_chars_sum": sum(row.get("sample_context_json_chars", 0) for row in measured_rows),
        "objects_emitted_sum": sum(int(stats.get("objects_emitted") or 0) for stats in sample_stats_rows),
        "objects_dropped_by_cap_sum": sum(int(stats.get("objects_dropped_by_cap") or 0) for stats in sample_stats_rows),
        "label_free_units_sum": sum(int(stats.get("label_free_units_in_chunk") or 0) for stats in sample_stats_rows),
        "bare_units_sum": sum(int(stats.get("bare_units_in_chunk") or 0) for stats in sample_stats_rows),
        "off_chunk_citable_units_sum": sum(len(row.get("citable_element_ids") or []) for row in sample_channel_rows),
        "semantics": "Sample identity context is attribution evidence derived from the T02 register over this document's "
                     "own IR; it names candidate samples for the model to disambiguate and is not an extracted record or "
                     "a binding. chunks_where_request_carried_context is measured from the serialized request, not from "
                     "the intent to inject, so a planned-but-not-called or reused chunk cannot count as sample-aware.",
    }
    evidence_summary = {
        "scope": "per planned chunk; a document's endpoint evidence repeats across its own chunks, so row sums are chunk totals, not document counts",
        "chunks_total": len(summary_rows),
        "chunks_with_evidence_report": len(evidence_rows),
        "planned_task_chunk_pairs": sum(report.get("tasks_in_scope", 0) for report in evidence_rows),
        "status_counts": dict(sorted(evidence_status_totals.items())),
        "evidence_rows_verified_verbatim_chunk_sum": sum(report.get("evidence_rows_verified_verbatim", 0) for report in evidence_rows),
        "evidence_rows_unverified_chunk_sum": sum(report.get("evidence_rows_unverified", 0) for report in evidence_rows),
        "alias_record_types": len(alias_index),
        "located_by_llm": False,
        "semantics": "Evidence status describes where planned-task support was found in this chunk's elements; it is not an extracted paper relation.",
    }
    run_manifest = {
        "run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat(),
        "document_filter": sorted(wanted) or "all_manifest_documents",
        "schema_version": schema["schema_metadata"]["version"], "runtime_registry_version": runtime["runtime_registry"]["version"],
        "model": model, "api_base_host": re.sub(r"/+$", "", api_base).split("/")[2] if "://" in api_base else "configured",
        "llm_called": total_calls > 0, "documents_total": len(results), "documents_passed": sum(1 for x in results if x.get("status") == "PASS"),
        "documents_partial_or_failed": sum(1 for x in results if x.get("status") != "PASS"),
        "chunk_ledger": run_ledger, "run_status": derive_run_status(run_ledger),
        "request_metrics_version": "1.0",
        "request_metrics_coverage": {"chunks_total": len(metric_rows), "chunks_measured": len(measured_rows),
                                     "legacy_or_unavailable": len(metric_rows) - len(measured_rows),
                                     "request_total_chars_sum": sum(row.get("request_total_chars", 0) for row in measured_rows),
                                     "prompt_tokens_observed_sum": sum(row.get("prompt_tokens_observed", 0) for row in measured_rows),
                                     "completion_tokens_observed_sum": sum(row.get("completion_tokens_observed", 0) for row in measured_rows),
                                     "elapsed_ms_sum": sum(row.get("elapsed_ms_total", 0) for row in measured_rows),
                                     "knowledge_channel_chars_sum": sum(row.get("knowledge_channel_chars", 0) for row in measured_rows),
                                     "chunks_with_knowledge_channel": sum(1 for row in measured_rows
                                                                          if row.get("knowledge_channel_injected"))},
        "validation_semantics": VALIDATION_SEMANTICS,
        "context_budget": {"max_context_chars_per_call": max_chars, "max_retries": max_retries,
                           "max_concurrent_requests": int(cfg["llm"].get("max_concurrent_requests", 3)),
                           "request_timeout_seconds": cfg["llm"].get("request_timeout_seconds", 600),
                           "semantics": "Effective values for this run; pilot_config.yaml itself is never rewritten by the runner."},
        "scope_filter": None if scope_filter is None else {
            "requested_pairs": sorted(f"{d}::{p}" for d, p in scope_filter),
            "pairs_with_contexts": sorted(f"{d}::{p}" for d, p in scope_pairs_seen),
            "pairs_without_contexts": sorted(f"{d}::{p}" for d, p in (set(scope_filter) - scope_pairs_seen)),
            "semantics": "Only these document/profile pairs were planned; every other profile of the filtered documents was out of rescue scope.",
        },
        "evidence_localization": evidence_summary,
        "knowledge_channels": knowledge_channel_summary,
        "sample_identity_channels": sample_identity_summary,
        "skipped_profiles": {
            "reason": "Runtime profile contract names record types the frozen Schema v0.4 does not declare. Schema was not modified and the expert request was not trimmed.",
            "profiles": len({row["profile_id"] for row in skipped_profiles}),
            "chunks_not_run": sum(row["planned_chunks"] for row in skipped_profiles),
            "planned_tasks_not_run": sum(row["planned_tasks"] for row in skipped_profiles),
            "entries": skipped_profiles,
        },
        "llm_calls": total_calls, "prompt_tokens": total_prompt_tokens, "completion_tokens": total_completion_tokens,
        "documents": results,
    }
    write_json(run_root / "run_manifest.json", run_manifest)
    write_json(PILOT_ROOT / cfg["output_dir"] / "latest_llm_run.json", {"run_id": run_id, "manifest": str((run_root / 'run_manifest.json').relative_to(PILOT_ROOT)), "status": run_manifest["run_status"]})
    return run_manifest


def flatten_run(run_root: Path) -> list[dict]:
    rows = []
    for path in sorted(run_root.glob("*/**/*.json")):
        if path.name in {"run_manifest.json"}:
            continue
        try:
            rows.append(read_json(path))
        except Exception:
            continue
    return rows


def source_href(doc_id: str, page: int | None, source_file: str, record: dict, report_directory: Path | None = None) -> str:
    report_directory = report_directory or (PILOT_ROOT / "output" / "html")
    source_path = (PILOT_ROOT / source_file).resolve()
    try:
        relative_source = os.path.relpath(source_path, report_directory.resolve()).replace("\\", "/")
        url = quote(relative_source, safe="/:._-")
    except ValueError:
        url = source_path.as_uri()
    if page:
        url += f"#page={int(page)}"
    return url


def make_report_html(doc_id: str, run_root: Path, chunks: list[dict], source_file: str, output_path: Path, run_status: str = "UNKNOWN", missing_or_failed_chunks: list[str] | None = None, ledger: dict | None = None, skipped_profiles: list[dict] | None = None) -> None:
    records, relations, unresolved = [], [], []
    for chunk in chunks:
        records.extend(chunk.get("records", []))
        relations.extend(chunk.get("relations", []))
        unresolved.extend(chunk.get("unresolved", []))
    section_for_type = {
        "CatalystSample": "Catalyst samples and composition", "Catalyst": "Catalyst samples and composition",
        "CatalystComponent": "Catalyst samples and composition", "Support": "Catalyst samples and composition",
        "Promoter": "Catalyst samples and composition", "PreparationProcess": "Preparation and synthesis",
        "CharacterizationProcess": "Characterization and measurements", "CharacterizationFeature": "Characterization and measurements",
        "PeakSignal": "Characterization and measurements", "SpectrumTrace": "Characterization and measurements",
        "Measurement": "Characterization and measurements", "PropertyObservation": "Characterization and measurements",
        "PerformanceTest": "Catalytic performance", "ConditionSet": "Catalytic performance",
        "QuantityRecord": "Values and quantities", "Claim": "Mechanistic argument and evidence",
        "Hypothesis": "Mechanistic argument and evidence", "Assertion": "Mechanistic argument and evidence",
        "Evidence": "Mechanistic argument and evidence", "Observation": "Mechanistic argument and evidence",
        "Limitation": "Mechanistic argument and evidence", "NegativeResult": "Mechanistic argument and evidence",
        "OpenQuestion": "Mechanistic argument and evidence", "InDocumentConflict": "Mechanistic argument and evidence",
    }
    grouped_records = {}
    label_by_id = {}
    for record in records:
        record_id = record.get("record_id")
        record_type = record.get("record_type")
        if isinstance(record_id, str):
            label_by_id[record_id] = record.get("canonical_label") or record.get("surface_form") or record_id
        section_key = record_type if isinstance(record_type, str) else "<invalid record_type>"
        grouped_records.setdefault(section_for_type.get(section_key, "Other structured records"), []).append(record)
    records_html = []
    for record in records:
        anchors = record.get("source_anchors", [])
        anchor_html = "".join(
            f'<a class="anchor" href="{html.escape(source_href(doc_id, anchor.get("page"), source_file, record, output_path.parent), quote=True)}" target="_blank">{html.escape(str(anchor.get("element_id")))} · p. {html.escape(str(anchor.get("page") or "?"))} · {html.escape(str(anchor.get("locator") or "source location"))}</a>'
            + (f'<blockquote>{html.escape(str(anchor.get("quote") or anchor.get("source_quote") or ""))}</blockquote>' if (anchor.get("quote") or anchor.get("source_quote")) else "")
            for anchor in anchors
        )
        records_html.append(
            "<article class='record'>"
            f"<div class='chips'><span>{html.escape(str(record.get('record_type','Record')))}</span><span>Mapping: {html.escape(str(record.get('mapping_status','')))}</span><span>Information: {html.escape(str(record.get('information_status','')))}</span><span>Origin: {html.escape(str(record.get('origin','')))}</span></div>"
            f"<h3 id='{html.escape(str(record.get('record_id','')), quote=True)}'>{html.escape(str(record.get('canonical_label') or record.get('surface_form') or record.get('record_id') or 'Unnamed record'))}</h3>"
            f"<p><b>Source term:</b> {html.escape(str(record.get('surface_form') or 'Not provided'))} · <b>Record ID:</b> {html.escape(str(record.get('record_id') or ''))}</p>"
            f"<pre>{html.escape(json.dumps(record.get('fields', {}), ensure_ascii=False, indent=2))}</pre>{anchor_html}</article>"
        )
    relation_rows = []
    for relation in relations:
        subject, obj = relation.get("subject_ref"), relation.get("object_ref")

        def endpoint_cell(ref, mapping_status):
            if not isinstance(ref, str):
                if ref is None and mapping_status == "UNRESOLVED_EXTERNAL_TARGET":
                    return "<td><i>target outside this document</i></td>"
                return f"<td><span class='bad'>invalid reference: {html.escape(json.dumps(ref, ensure_ascii=False)[:120])}</span></td>"
            return (f"<td><a href='#{html.escape(ref, quote=True)}'>"
                    f"{html.escape(str(label_by_id.get(ref, ref)))}</a></td>")
        predicate = relation.get("predicate")
        predicate_text = predicate if isinstance(predicate, str) else json.dumps(predicate, ensure_ascii=False)[:120]
        mapping = relation.get("mapping_status")
        relation_rows.append(f"<tr>{endpoint_cell(subject, mapping)}<td>{html.escape(str(predicate_text))}</td>"
                             f"{endpoint_cell(obj, mapping)}<td>{html.escape(json.dumps(relation.get('qualifiers', {}), ensure_ascii=False))}</td></tr>")
    grouped_html = "".join(f"<details open><summary>{html.escape(section)} ({len(group)})</summary>{''.join(records_html[records.index(record)] for record in group)}</details>" for section, group in grouped_records.items())
    unresolved_html = "".join(f"<li><pre>{html.escape(json.dumps(item, ensure_ascii=False, indent=2))}</pre></li>" for item in unresolved) or "<li>No explicit unresolved items.</li>"
    ledger = ledger or {}
    gap = ledger.get("LLM_CALL_FAILED", 0) + ledger.get("NOT_RUN", 0)
    ledger_line = (f"Chunk ledger: planned {ledger.get('planned', 0)} · structurally valid {ledger.get('VALID', 0)} · needs review {ledger.get('NEEDS_REVIEW', 0)} · "
                   f"call failed {ledger.get('LLM_CALL_FAILED', 0)} · not run {ledger.get('NOT_RUN', 0)}." if ledger else "")
    empty_line = (f"{gap} chunks failed or were not run. This is a processing gap and <b>does not mean the paper contains no relevant information</b>."
                  if gap else "No source-grounded structured records were emitted for this document.")
    skipped_profiles = skipped_profiles or []
    skipped_line = " ".join(
        f"{item.get('profile_id')} (undeclared record type(s): {', '.join(item.get('undeclared_record_types', []))}; "
        f"{item.get('planned_chunks', 0)} chunk(s) not run: {', '.join(item.get('chunks', []))}; "
        f"{item.get('planned_tasks', 0)} planned task(s) not sent)"
        for item in skipped_profiles)
    skipped_note = (f"<p class='bad'>Profile not run: {html.escape(skipped_line)}. The runtime registry requests a record type the frozen "
                    "Schema v0.4 does not declare, so its prompt contract cannot compile. The Schema was not modified and the expert request was not "
                    "trimmed; this is a material gap awaiting expert decision, not an absence of relevant content in the paper.</p>"
                    if skipped_profiles else "")
    metrics_rows = []
    for chunk in chunks:
        m = chunk.get("request_metrics", {})
        if not m or m.get("measurement_status") == "LEGACY_NOT_RECORDED":
            metrics_rows.append(f"<tr><td>{html.escape(str(chunk.get('profile_id')))} / {html.escape(str(chunk.get('chunk_id')))}</td><td colspan='10'>Historical chunk: {html.escape(m.get('measurement_status', 'LEGACY_NOT_RECORDED'))}</td></tr>")
            continue
        metric_values = [
            f"{chunk.get('profile_id')} / {chunk.get('chunk_id')}", m.get("system_message_chars"), m.get("schema_output_contract_chars"),
            m.get("route_hints_json_chars", 0) + m.get("relation_hints_json_chars", 0) + m.get("hit_feature_templates_json_chars", 0), m.get("source_context_text_chars"),
            f"{m.get('context_budget_chars_used')} / {m.get('context_budget_chars_limit')}", m.get("request_total_chars"),
            f"{m.get('prompt_tokens_observed')} / {m.get('completion_tokens_observed')}",
            f"{m.get('elapsed_ms_total')} ms", f"{m.get('retry_count')} / {', '.join(m.get('error_types', [])) or '无'}",
        ]
        cells = "".join(f"<td>{html.escape(str(value if value is not None else '未知'))}</td>" for value in metric_values)
        metrics_rows.append("<tr>" + cells + "</tr>")
    metrics_html = "<table><thead><tr><th>Chunk</th><th>System chars</th><th>Schema contract chars</th><th>Route/relation/template chars</th><th>Source text chars</th><th>Context used / limit</th><th>Total request chars</th><th>Prompt / completion tokens</th><th>Elapsed time</th><th>Retries / error types</th></tr></thead><tbody>" + "".join(metrics_rows) + "</tbody></table>"
    structural_valid = sum(1 for chunk in chunks if chunk.get("schema_validation_status") == "PASS")
    structural_invalid = sum(1 for chunk in chunks if chunk.get("schema_validation_status") == "FAIL")
    evidence_body_rows = []
    for chunk in chunks:
        report = chunk.get("evidence_localization")
        if not report:
            continue
        for task_row in report.get("tasks", []):
            anchors = ", ".join(task_row.get("anchor_element_ids", [])[:6]) or "—"
            forms = ", ".join(task_row.get("located_missing_forms", [])[:4]) or "—"
            kinds = ", ".join(task_row.get("table_or_figure_evidence", [])) or "—"
            evidence_body_rows.append(
                "<tr>" + "".join(f"<td>{html.escape(str(value))}</td>" for value in (
                    f"{chunk.get('profile_id')} / {chunk.get('chunk_id')}", task_row.get("task_id"),
                    task_row.get("canonical_predicate"), task_row.get("evidence_status"),
                    ", ".join(task_row.get("missing_endpoint_roles", [])) or "—", anchors, kinds, forms,
                    f"{task_row.get('verified_evidence_count', 0)} / {task_row.get('unverified_evidence_count', 0)}")) + "</tr>")
    if evidence_body_rows:
        evidence_html = ("<table><thead><tr><th>Chunk</th><th>Planned task</th><th>Predicate</th><th>Evidence status</th>"
                         "<th>Missing endpoint</th><th>Located anchors</th><th>Table/figure kinds</th>"
                         "<th>Located registry forms</th><th>Verified / unverified rows</th></tr></thead><tbody>"
                         + "".join(evidence_body_rows) + "</tbody></table>"
                         + "<p class='note'>Evidence status describes where support for a catalog-driven planned task was found "
                           "inside this chunk's elements (IN_CHUNK), in a sibling part of the same document (SIBLING_CHUNK), "
                           "outside the chunk plan (OUTSIDE_CHUNK_PLAN), or not at all (NOT_GROUNDED_AND_NOT_FOUND). "
                           "Located evidence is retrieval support for review; none of it is an extracted paper relation.</p>")
    else:
        evidence_html = "<p class='note'>NOT_RECORDED — this run was produced before per-chunk evidence localization was wired in.</p>"
    html_doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(doc_id)} · Expert Review</title><style>
body{{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#f3f5f8;color:#18202a}}header{{background:#172b4d;color:#fff;padding:24px 5vw}}main{{max-width:1280px;margin:24px auto;padding:0 20px}}.summary,.record,details{{background:#fff;border:1px solid #dfe3e8;border-radius:10px;padding:18px;margin:14px 0}}details summary{{font-size:18px;font-weight:650;cursor:pointer}}.chips{{display:flex;gap:8px;flex-wrap:wrap}}.chips span{{background:#e9eef8;padding:4px 9px;border-radius:12px;font-size:12px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#f7f8fa;padding:12px;border-radius:6px}}.anchor{{display:inline-block;margin:4px 6px 4px 0;color:#075fb5}}blockquote{{border-left:3px solid #93a8c8;margin:8px 0;padding-left:10px;color:#4c5868}}table{{width:100%;border-collapse:collapse;background:#fff}}td,th{{border:1px solid #dfe3e8;padding:8px;text-align:left;vertical-align:top}}.note{{color:#586779}}.bad{{background:#fff2df;padding:12px;border-radius:8px}}.pass{{color:#237346;font-weight:700}}.fail{{color:#a63636;font-weight:700}}
</style></head><body><header><h1>{html.escape(doc_id)} · Expert Review</h1><div>Candidate Schema v0.4 · Model {html.escape(chunks[0].get('model','unknown') if chunks else 'unknown')} · English structured extraction; source quotations remain verbatim</div></header><main>
<section class="summary"><h2>Run summary</h2><p>Document status: <b>{html.escape(run_status)}</b> · Records {len(records)} · Relations {len(relations)} · Unresolved {len(unresolved)}</p><p>{html.escape(ledger_line)}</p><p>v0.4 structural validation by chunk: <span class="pass">PASS {structural_valid}</span> · <span class="fail">FAIL {structural_invalid}</span> · NOT RUN {sum(1 for chunk in chunks if chunk.get('schema_validation_status') not in {'PASS','FAIL'})}</p><p>Failed or missing chunks: {html.escape(', '.join(missing_or_failed_chunks or []) or 'None')}</p>{skipped_note}<p>Source paper: <a href="{html.escape(source_href(doc_id,None,source_file,{},output_path.parent),quote=True)}">{html.escape(source_file)}</a></p><p class="bad">Structural validation does not establish scientific correctness or completeness. Review each source anchor and quotation. Failed or missing chunks are processing gaps, not evidence that the paper lacks information. Figures/images are not visually interpreted unless explicitly stated in the run metadata.</p></section>
<h2>Evidence-linked records by domain</h2>{grouped_html if records else f'<p>{empty_line}</p>'}
<h2>Relation map</h2><table><thead><tr><th>Subject</th><th>Predicate</th><th>Object</th><th>Qualifiers</th></tr></thead><tbody>{''.join(relation_rows) if relation_rows else '<tr><td colspan="4">No relations emitted</td></tr>'}</tbody></table>
<h2>Unresolved items and warnings</h2><ul>{unresolved_html}</ul><p>{html.escape('; '.join(w for chunk in chunks for w in chunk.get('warnings', [])))}</p>
<h2>Planned task evidence localization</h2>{evidence_html}
<h2>Request and run measurements</h2>{metrics_html}</main></body></html>"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_doc, encoding="utf-8")


def generate_html(cfg: dict) -> dict:
    latest = read_json(PILOT_ROOT / cfg["output_dir"] / "latest_llm_run.json")
    run_root = PILOT_ROOT / cfg["output_dir"] / "llm_extractions" / latest["run_id"]
    run_manifest_path = run_root / "run_manifest.json"
    run_manifest = read_json(run_manifest_path) if run_manifest_path.exists() else {}
    run_docs = {item["document_id"]: item for item in run_manifest.get("documents", [])}
    prep = read_json(PILOT_ROOT / cfg["output_dir"] / "preprocessing_manifest.json")
    by_doc = {item["document_id"]: item for item in prep["documents"]}
    all_chunks = flatten_run(run_root)
    doc_ids = sorted(by_doc)
    html_root = PILOT_ROOT / cfg["output_dir"] / "html" / latest["run_id"]
    reports = []
    run_ledger = {key: 0 for key in CHUNK_STATUSES}
    run_ledger["planned"] = 0
    ledger_complete = True
    for doc_id in doc_ids:
        chunks = [item for item in all_chunks if item.get("document_id") == doc_id]
        source_file = by_doc[doc_id]["path"]
        out = html_root / f"{doc_id}.html"
        doc_summary = run_docs.get(doc_id, {})
        doc_chunk_ledger = doc_summary.get("chunk_ledger")
        if doc_chunk_ledger:
            expected = doc_chunk_ledger.get("planned", len(chunks))
        else:
            expected = len(chunks)
            ledger_complete = False
        statuses = [item.get("status", "NOT_RUN") for item in chunks] + ["NOT_RUN"] * max(0, expected - len(chunks))
        ledger = chunk_ledger(statuses)
        for key, value in ledger.items():
            run_ledger[key] = run_ledger.get(key, 0) + value
        doc_status = ("NOT_STARTED" if expected == 0 else document_status(ledger))
        failures = [f"{item.get('profile_id')}:{item.get('chunk_id')} ({item.get('status')})"
                    for item in chunks if item.get("status") not in {"VALID", "NEEDS_REVIEW"}]
        doc_skips = doc_summary.get("skipped_profiles", [])
        make_report_html(doc_id, run_root, chunks, source_file, out, doc_status, failures, ledger, doc_skips)
        reports.append({
            "document_id": doc_id, "status": doc_status, "html": str(out.relative_to(PILOT_ROOT)),
            "chunks": len(chunks), "expected_chunks": expected,
            "chunk_ledger": ledger,
            "skipped_profiles": [item.get("profile_id") for item in doc_skips],
            "records": sum(len(item.get("records", [])) for item in chunks),
            "relations": sum(len(item.get("relations", [])) for item in chunks),
            "failed_or_missing_chunks": ledger["LLM_CALL_FAILED"] + ledger["NOT_RUN"],
        })
    run_status = derive_run_status(run_ledger) if ledger_complete else "LEDGER_INCOMPLETE"
    row_html = []
    for item in reports:
        counts = html_chunk_status_counts(item["chunk_ledger"])
        row_html.append(f"<tr><td><a href='{html.escape(Path(item['html']).name,quote=True)}'>{html.escape(item['document_id'])}</a></td><td>{html.escape(item['status'])}</td><td>{counts['schema_valid']}/{item['expected_chunks']}</td><td>{counts['schema_invalid']}</td><td>{counts['call_failed']}</td><td>{counts['not_run']}</td><td>{item['records']}</td><td>{item['relations']}</td></tr>")
    rows = "".join(row_html)
    index_html = f"<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Pilot Expert Review Overview</title><style>body{{font-family:Segoe UI,Arial,sans-serif;max-width:1100px;margin:32px auto;padding:0 18px;color:#18202a}}table{{width:100%;border-collapse:collapse}}td,th{{padding:10px;border:1px solid #dfe3e8}}th{{background:#eef2f7}}.note{{background:#fff7db;padding:12px}}.bad{{background:#ffecec;padding:12px;border:1px solid #e0a0a0}}.badge{{display:inline-block;padding:3px 10px;border-radius:12px;background:{'#2f7d4f' if run_status == 'COMPLETE' else '#b4531d'};color:#fff;font-weight:600}}</style><h1>Expert Feedback Pilot · LLM Extraction Review</h1><p>Run ID: {html.escape(latest['run_id'])} · Overall status: <span class='badge'>{html.escape(run_status)}</span> · Model: {html.escape(next((x.get('model','') for x in all_chunks if x.get('model')), 'unknown'))}.</p><div class='bad'><b>Chunk ledger:</b> planned {run_ledger['planned']} · structurally valid {run_ledger['VALID']} · needs review {run_ledger['NEEDS_REVIEW']} · call failed {run_ledger['LLM_CALL_FAILED']} · not run {run_ledger['NOT_RUN']} chunks.<br>Failed or missing chunks are processing gaps and <b>do not mean the paper contains no relevant information</b>; rerun them before drawing conclusions.</div><p class='note'>Model-generated candidate records. Structural validation does not establish scientific correctness or completeness.{'Planned chunk count is estimated from files on disk.' if not ledger_complete else 'Planned chunk count is reconciled with the run ledger.'}</p><table><thead><tr><th>Document</th><th>Status</th><th>Schema-valid chunks / planned</th><th>Schema-invalid chunks</th><th>Call failed</th><th>Not run</th><th>Candidate records</th><th>Candidate relations</th></tr></thead><tbody>{rows}</tbody></table></html>"
    html_root.mkdir(parents=True, exist_ok=True)
    (html_root / "index.html").write_text(index_html, encoding="utf-8")
    summary = {"run_id": latest["run_id"], "run_status": run_status, "ledger_complete": ledger_complete,
               "chunk_ledger": run_ledger, "documents": len(reports),
               "validation_semantics": run_manifest.get("validation_semantics", VALIDATION_SEMANTICS),
               "request_metrics_coverage": run_manifest.get("request_metrics_coverage", {
                   "chunks_total": len(all_chunks), "chunks_measured": sum(1 for item in all_chunks if item.get("request_metrics", {}).get("measurement_status") == "RECORDED"),
                   "legacy_or_unavailable": sum(1 for item in all_chunks if not item.get("request_metrics") or item.get("request_metrics", {}).get("measurement_status") == "LEGACY_NOT_RECORDED"),
               }),
               "records": sum(x["records"] for x in reports), "relations": sum(x["relations"] for x in reports),
               "reports": reports, "index_html": str((html_root / 'index.html').relative_to(PILOT_ROOT))}
    write_json(html_root / "html_report_manifest.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["preflight", "extract", "report", "all"], default="all")
    parser.add_argument("--document-id", help="Optional document filter for a controlled extraction check; comma-separated ids run as one batch.")
    parser.add_argument("--max-chunks", type=int, help="Optional chunk limit for a controlled extraction check.")
    parser.add_argument("--resume-run-id", help="Resume an existing run directory, reusing already completed chunks.")
    args = parser.parse_args()
    cfg = config()
    if args.stage == "report":
        result = generate_html(cfg)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.stage == "preflight":
        env_name = cfg["llm"].get("api_key_env", "LLM_API_KEY")
        print(json.dumps({"credential_configured": bool(os.environ.get(env_name)), "credential_env_name": env_name, "model": os.environ.get(cfg["llm"]["model_env"], cfg["llm"]["default_model"]), "api_base": os.environ.get(cfg["llm"]["api_base_env"], cfg["llm"]["default_api_base"]), "input_documents": len(read_json(PILOT_ROOT / cfg["output_dir"] / "preprocessing_manifest.json")["documents"]), "llm_api_key_value_printed": False}, ensure_ascii=False, indent=2))
        return 0 if os.environ.get(env_name) else 2
    result = run_extraction(cfg, document_filter=args.document_id, max_chunks=args.max_chunks, resume_run_id=args.resume_run_id)
    print(json.dumps({key: result.get(key) for key in ("run_id", "run_status", "chunk_ledger", "model", "documents_total", "documents_passed", "documents_partial_or_failed", "llm_calls", "prompt_tokens", "completion_tokens", "llm_called")}, ensure_ascii=False, indent=2))
    if args.stage == "all":
        report = generate_html(cfg)
        print(json.dumps({"html_report": {k: report[k] for k in ("run_status", "ledger_complete", "chunk_ledger", "records", "relations", "index_html")}}, ensure_ascii=False, indent=2))
    return 0 if result.get("run_status") == "COMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
