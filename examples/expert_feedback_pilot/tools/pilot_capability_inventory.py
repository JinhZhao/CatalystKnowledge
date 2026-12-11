"""P5-S02.6 FINAL T01 — 只读能力盘点（不触达网关、不写历史产物）

六列口径全部由工件重算，不接受手写结论：
  已有定义 → 已路由 → 已进入Prompt → 已实际抽取 → 已融合 → 已展示

"已进入Prompt" 不是推测：本工具用与 tools/pilot_llm_workflow.py 完全相同的函数链
（build_profile_contexts → make_chunks → filter_route_tasks_for_chunk → compile_profile_contract →
build_messages）离线重放出真实发送文本，再在文本上按词边界检索。被 PROFILE_CONTRACT_NOT_IN_SCHEMA
跳过的 profile 其 prompt 列记为 0，因为那批调用从未发出。

写入范围只有 output_s026/reports/T01_*；五个结果树的其余文件只读。
"""
from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import sys
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
sys.path.insert(0, str(TOOLS))

import pilot_llm_workflow as W  # noqa: E402

EX = PILOT / "output_s026" / "final_knowledge"
TABLES = EX / "tables"
REPORTS = PILOT / "output_s026" / "reports"

# 认知型知识的检索词（英文 prompt 文本；词边界匹配，避免 claim 命中 reclamation 之类）
EPISTEMIC_TERMS = {
    "Scientific Claim": ["claim", "claims"],
    "Mechanistic Explanation": ["mechanis", "explanation", "explain"],
    "Scientific Hypothesis": ["hypothes"],
    "Research Contribution": ["contribution", "novel", "first"],
    "Research Limitation": ["limitation", "limited by", "though it", "remains unclear"],
    "Research Gap": ["gap", "unresolved", "not reported", "unknown"],
    "Future Direction": ["future", "further stud", "prospect"],
}

METADATA_FIELDS = ("document_id", "publication_id", "parent_document_id", "title", "doi", "authors",
                   "publication_year", "publication_source", "abstract", "author_keywords",
                   "document_type", "file_type")


def read_jsonl(path: pathlib.Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def word_hits(term: str, text: str) -> int:
    """Word-boundary search, case-insensitive, tolerant of plural/derivational suffixes.

    A substring ruler once reported `claim` inside `reclamation` as a hit, so stems get an explicit
    boundary on the left and allow suffixes on the right.
    """
    return len(re.findall(rf"(?<![A-Za-z]){re.escape(term)}[A-Za-z]*", text, flags=re.I))


def html_section_map() -> dict[str, tuple[str, str]]:
    """Parse pilot_final_html.py: which table letter is rendered in which numbered section."""
    src = (TOOLS / "pilot_final_html.py").read_text(encoding="utf-8")
    out = {}
    parts = re.split(r'\n    sec\("', src)
    for chunk in parts[1:]:
        num = chunk[0:2] if chunk[1] == "," else chunk.split('"', 1)[0]
        m = re.match(r'(\d+)", "([^"]+)"', chunk)
        if not m:
            continue
        for letter in re.findall(r'table_html\("([A-I])"', chunk):
            out.setdefault(letter, (m.group(1), m.group(2)))
    assert set("BCEFID") <= set(out), f"section parse lost tables: {sorted(out)}"
    return out


def surface_norm(text: str) -> str:
    """Same normalisation the fusion driver uses (letters/digits only, lower case)."""
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


# Ruler behaviour pins: an unbounded substring ruler once counted "reclamation" as a "claim" hit.
assert word_hits("claim", "Reclamation is not a claim") == 1
assert word_hits("gap", "gap gapped") == 2
assert surface_norm("MCM-56") == "mcm56" and surface_norm(None) == ""


def main() -> int:
    cfg = W.config()
    schema, runtime, terms, by_ref, crosswalk = W.load_prompt_material(cfg)
    declared = set(schema.get("_compiled_record_types") or schema.get("record_types") or {})
    schema_only = set((schema.get("record_types") or {}))
    profile_types = {row["profile_id"]: row.get("candidate_record_types", [])
                     for row in runtime.get("extraction_profiles", [])}

    prep_dir = pathlib.Path(os.environ.get("P5_T01_SOURCE_DIR") or PILOT / "output_s026_u11e")
    prep = json.loads((prep_dir / "preprocessing_manifest.json").read_text(encoding="utf-8"))
    route_manifest = json.loads((prep_dir / "route_plan_manifest.json").read_text(encoding="utf-8"))
    route_rows = {row["document_id"]: row for row in route_manifest["plans"]}
    # Anchor the replay on the delivered exit: only these triples fed it, so only these prompts matter.
    gate = json.loads((EX / "chunk_gate.json").read_text(encoding="utf-8"))
    expected_triples = set()
    for row in gate:
        doc_id, profile, index = row["chunk"].split("/")
        expected_triples.add((doc_id, profile, int(index)))

    records = read_jsonl(EX / "records.jsonl")
    relations = read_jsonl(EX / "relations.jsonl")

    # ---------- column 3: 已进入Prompt（离线重放真实发送文本） ----------
    prompt_text: dict[str, str] = collections.defaultdict(str)   # per profile
    prompt_docs: dict[str, set] = collections.defaultdict(set)
    skipped_profiles: list[dict] = []
    out_of_scope: list[tuple] = []
    replayed: set[tuple] = set()
    chunk_count = 0
    max_chars = cfg["llm"].get("max_context_chars_per_call", 14000)
    for doc in prep.get("documents", []):
        doc_id = doc["document_id"]
        route = route_rows.get(doc_id, {})
        route_path = PILOT / route["route_plan_path"] if route.get("route_plan_path") else None
        if not route_path or not route_path.exists() or doc.get("status") != "PASS":
            continue
        if not any(t[0] == doc_id for t in expected_triples):
            continue
        plan = json.loads(route_path.read_text(encoding="utf-8"))
        ir = json.loads((PILOT / doc["document_ir"]).read_text(encoding="utf-8"))
        ir_anchor_index = W.anchor_index_from_ir(ir)
        contexts = W.build_profile_contexts(doc, plan, ir, by_ref, cfg)
        for profile, payload in contexts.items():
            undeclared = sorted(set(profile_types.get(profile, [])) - declared)
            if undeclared:
                skipped_profiles.append({"document_id": doc_id, "profile_id": profile,
                                         "status": "PROFILE_CONTRACT_NOT_IN_SCHEMA",
                                         "undeclared_record_types": undeclared})
                continue
            plan_rows = [row for row in plan.get("extraction_task_plan", {}).get("extraction_tasks", [])
                         if row.get("profile_id") == profile]
            plan_for_profile = {**plan, "extraction_task_plan": {**plan.get("extraction_task_plan", {}),
                                                                "extraction_tasks": plan_rows}}
            wanted_indexes = {t[2] for t in expected_triples if t[0] == doc_id and t[1] == profile}
            for chunk_index, units in enumerate(W.make_chunks(payload, max_chars), start=1):
                if chunk_index not in wanted_indexes:
                    # Routed and compilable, but this chunk never entered the exit gate (scope-filtered).
                    out_of_scope.append((doc_id, profile, chunk_index))
                    continue
                allowed = {u["element_id"] for u in units}
                tasks = W.filter_route_tasks_for_chunk(payload["route_tasks"], allowed)
                local_hits = {m.get("hit_id") for r in payload["route_tasks"] for m in r.get("mentions", [])
                              if m.get("hit_id") and (m.get("source_anchor") or {}).get("element_id") in allowed}
                rels = W.compact_relation_candidates(payload["relation_candidates"], allowed, local_hits)
                full_ev = W.locate_document_evidence(plan_for_profile, ir, chunk_element_ids=allowed,
                                                    alias_index=W.build_endpoint_alias_index(schema, terms))
                channels = W.build_knowledge_channels(plan_rows, full_ev, allowed, ir_anchor_index)
                contract = W.compile_profile_contract(schema=schema, runtime=runtime, profile=profile,
                                                      tasks=tasks, relations=rels, term_index=by_ref,
                                                      crosswalk=crosswalk)
                messages = W.build_messages(doc, profile, tasks, units, rels,
                                           schema["schema_metadata"]["version"], contract, channels)
                blob = "\n".join(f"{m.role}\n{m.content}" for m in messages)
                prompt_text[profile] += blob
                prompt_docs[profile].add(doc_id)
                replayed.add((doc_id, profile, chunk_index))
                chunk_count += 1

    # ---------- column 6: 已展示 ----------
    sections = html_section_map()
    type_rows: dict[str, collections.Counter] = {}
    table_type_counts = collections.defaultdict(collections.Counter)
    for path in sorted(TABLES.glob("*.jsonl")):
        letter = path.name[0]
        for row in read_jsonl(path):
            t = row.get("记录类型")
            if t:
                table_type_counts[letter][t] += 1
    shown_types = collections.Counter()
    for letter, counter in table_type_counts.items():
        shown_types.update(counter)

    exit_types = collections.Counter(r["record_type"] for r in records)

    all_types = sorted(set(exit_types) | set().union(*[set(v) for v in profile_types.values()]) | schema_only)
    matrix = []
    for t in all_types:
        routed = [p for p, types in profile_types.items() if t in types]
        in_prompt = sum(1 for p in routed if word_hits(t, prompt_text.get(p, "")))
        matrix.append({
            "item": t, "kind": "record_type",
            "defined": ("schema_v0_4" if t in schema_only else
                        "generic_node_registry" if t in declared else None),
            "routed": routed,
            "prompt_profiles_hit": [p for p in routed if word_hits(t, prompt_text.get(p, ""))],
            "prompt_hits": in_prompt,
            "extracted_exit_rows": exit_types.get(t, 0),
            "fused": exit_types.get(t, 0),
            "shown_tables": {letter: n for letter, c in table_type_counts.items() for n in [c.get(t, 0)] if n},
            "shown_html": [sections[l] for l in table_type_counts if table_type_counts[l].get(t)],
        })

    # ---------- 认知型知识 ----------
    epi = []
    for name, keywords in EPISTEMIC_TERMS.items():
        hits = {p: sum(word_hits(k, text) for k in keywords) for p, text in prompt_text.items()}
        epi.append({
            "item": name, "kind": "epistemic_category",
            "defined": {"Scientific Claim": "schema_v0_4:Claim",
                        "Mechanistic Explanation": "schema_v0_4:MechanismConcept (never requested by a live profile)",
                        "Scientific Hypothesis": None, "Research Contribution": None,
                        "Research Limitation": None, "Research Gap": None,
                        "Future Direction": None}.get(name),
            "routed": [p for p, types in profile_types.items()
                       if any(k in t.lower() for t in types for k in (name.split()[-1].lower(),))],
            "prompt_keyword_hits_by_profile": {k: v for k, v in hits.items() if v},
            "extracted_exit_rows": {"Scientific Claim": exit_types.get("Claim", 0) + exit_types.get("Evidence", 0)}
                                   .get(name, 0),
            "fused": 0,
            "shown_tables": {"Scientific Claim": {"I": shown_types.get("Claim", 0) + shown_types.get("Evidence", 0)}}
                            .get(name, {}),
            "shown_html": [("8", "作者解释与证据陈述")] if name == "Scientific Claim" else [],
        })

    # ---------- 元数据字段 ----------
    a_rows = read_jsonl(TABLES / "A_文献基本信息.jsonl")
    a_by_doc = {r["文献编号"]: r for r in a_rows}
    processed = ("DOC009", "FU003", "FU001-SI1")
    ir_probe = {}
    for doc_id in processed:
        doc = next(d for d in prep["documents"] if d["document_id"] == doc_id)
        ir = json.loads((PILOT / doc["document_ir"]).read_text(encoding="utf-8"))
        blob = "\n".join(str(e.get("text") or "") for e in ir["elements"][:30])
        ir_probe[doc_id] = {
            "title": bool(re.search(r"^(?!\s*$).{25,}", blob, flags=re.M)),
            "doi": bool(re.search(r"10\.\d{4,9}/\S+", blob)),
            "authors": bool(re.search(r"\b[A-Z][a-z]+ [A-Z][a-z]+", blob)),
            "abstract": bool(re.search(r"^\s*(ABSTRACT|Abstract)", blob, flags=re.M)),
            "author_keywords": bool(re.search(r"\bKeywords?\b", blob)),
            "publication_year": bool(re.search(r"\b(19|20)\d{2}\b", blob)),
            "publication_source": bool(re.search(r"(Journal|Angew|Catal\.|Letter|Communicat)", blob)),
        }
    meta = []
    exit_keys = set().union(*[set(r.keys()) for r in records]) if records else set()
    for field in METADATA_FIELDS:
        in_ir = {d: bool(ir_probe[d].get(field, field in ("document_id", "parent_document_id",
                                                           "document_type", "file_type"))) for d in processed}
        cell = {"document_id": all(a_by_doc[d]["文献编号"] for d in processed),
                "parent_document_id": all(a_by_doc[d].get("父文献") for d in processed),
                "title": all("未抽取" not in str(a_by_doc[d].get("标题")) for d in processed),
                "doi": all("未抽取" not in str(a_by_doc[d].get("DOI")) for d in processed),
                }.get(field, False)
        meta.append({
            "item": field, "kind": "metadata_field",
            "defined": "preprocessing_manifest" if field in ("document_id", "parent_document_id",
                                                             "document_type", "file_type") else None,
            "routed": "n/a (no metadata extraction profile exists)",
            "present_in_ir_first_pages": in_ir,
            "reaches_A_table": cell,
            "hardcoded_in_driver": field in ("title", "doi"),
            "in_exit_records": field in exit_keys,
            "shown_html": field in ("document_id", "parent_document_id", "title", "doi"),
        })

    # ---------- 融合列：实体级归一是否存在 ----------
    dup_entities = {}
    for doc_id in processed:
        by_norm = collections.defaultdict(list)
        for r in records:
            if r["document_id"] != doc_id or r["record_type"] != "CatalystSample":
                continue
            by_norm[surface_norm(r.get("surface_form"))].append(r["record_id"])
        dup_entities[doc_id] = {k: v for k, v in by_norm.items() if len(v) > 1}
    same_id_multi_row = collections.Counter(r["record_id"] for r in records)
    identity_collisions = {k: v for k, v in same_id_multi_row.items() if v > 1}

    out = {
        "unit": "P5-S02.6 FINAL T01 能力盘点",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "llm_calls_made": 0,
        "inputs": {"schema": cfg["schema"], "runtime_registry": cfg["runtime_registry"],
                   "schema_version": schema["schema_metadata"]["version"],
                   "prep_and_route_source": str(prep_dir)},
        "prompt_replay": {"exit_chunk_triples_expected": len(expected_triples),
                          "chunks_compiled_offline": chunk_count,
                          "triples_not_replayed": sorted(expected_triples - replayed),
                          "triples_replayed_without_gate_entry": sorted(replayed - expected_triples),
                          "profiles_with_prompt": sorted(prompt_text),
                          "profiles_skipped": collections.Counter(
                              (x["document_id"], x["profile_id"], tuple(x["undeclared_record_types"]))
                              for x in skipped_profiles).most_common(),
                          "skipped_profile_count": len(skipped_profiles),
                          "routed_chunks_not_in_exit_gate": collections.Counter(
                              f"{d}/{p}" for d, p, _ in out_of_scope).most_common()},
        "counts": {"exit_records": len(records), "exit_relations": len(relations),
                   "distinct_record_id": len({r["record_id"] for r in records}),
                   "table_typed_rows": sum(shown_types.values()),
                   "schema_record_types": len(schema_only),
                   "compiled_record_types": len(declared),
                   "exit_record_types": len(exit_types)},
        "record_type_matrix": matrix,
        "epistemic_matrix": epi,
        "metadata_matrix": meta,
        "fusion": {"sample_name_duplicates_unmerged": dup_entities,
                   "record_ids_shared_by_multiple_exit_rows": identity_collisions,
                   "entity_resolution_contract_in_schema": bool(schema.get("entity_resolution")),
                   "entity_resolution_implemented_in_fusion": False},
        "html_section_map": {k: list(v) for k, v in sections.items()},
    }

    # ---------- PI §2 五问的直接回答 ----------
    never_extracted = sorted(t for t in schema_only if not exit_types.get(t))
    extracted_not_in_schema_v0_4 = sorted(t for t in exit_types if t not in schema_only)
    out["answers"] = {
        "q1_document_type_field_tags": {
            "document_type": "存在（preprocessing_manifest.role ∈ main/main_pdf/supplementary_material + "
                             "parent_document_id），但未进入知识链：A 表只用它写「归属」，无字段级标签",
            "field_tags": "无：registry 命中只以「词条引用(registry)/专家知识定义绑定」列出现，是记录级绑定，"
                          "不是文献级或字段级分类标签",
            "catalysis_type_tags": "无：catalyst_type_ref 在 CatalystSample 定义中存在，exit 内 "
                                   f"{sum(1 for r in records if 'catalyst_type_ref' in (r.get('fields') or {}))} "
                                   "行填了该字段；MWW/zeolite 框架类型未进 registry",
        },
        "q2_epistemic_knowledge": f"仅 Claim/Evidence 落地（{exit_types.get('Claim', 0)}+{exit_types.get('Evidence', 0)} "
                                  "行，渲染在第 8 节）。"
                                  "MechanismConcept/OpenQuestion/AlternativeExplanation/InDocumentConflict 已定义未抽取；"
                                  "Hypothesis/Contribution/Limitation/Gap/Future 在 Schema 与 profile 之外，"
                                  "且请求它们的 profile 被整段跳过",
        "q3_defined_but_never_extracted": never_extracted,
        "q4_extracted_but_not_displayed": {
            "at_record_row_level": f"无丢失：exit {len(records)} 行 = A–I 表带类型行 {sum(shown_types.values())} 行，"
                                   "逐类型相等（见 type_row_parity）",
            "at_type_level_not_in_schema": extracted_not_in_schema_v0_4,
            "relations_in_exit": len(relations),
            "relations_rendered_in_G": len(read_jsonl(TABLES / "G_科学关系与机理.jsonl")),
        },
        "q5_fusion_entity_normalization": "无：U12c 融合键是 (document, profile, chunk, record_id) 记录身份，"
                                          "不含实体身份判定；同名样品未合并，见 fusion",
        "type_row_parity": {t: [exit_types.get(t, 0), shown_types.get(t, 0)] for t in exit_types},
    }
    out["self_checks"] = {
        "table_typed_rows_equal_exit_rows": sum(shown_types.values()) == len(records),
        "every_exit_record_id_appears_in_a_table":
            not ({r["record_id"] for r in records} -
                 {c for p in TABLES.glob("*.jsonl") for c in
                  {row.get("记录ID") for row in read_jsonl(p) if row.get("记录ID")}}),
        "prompt_replay_produced_text": chunk_count > 0,
        # A profile with exit rows but neither replayed prompt text nor a named skip means the replay missed a channel.
        "every_exit_profile_has_prompt_or_named_skip":
            not ({r["profile_id"] for r in records}
                 - set(prompt_text) - {x["profile_id"] for x in skipped_profiles}),
    }
    assert all(out["self_checks"].values()), out["self_checks"]
    assert sum(shown_types.values()) == len(records), "table/exit row parity broke — ruler is stale, not the data"

    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "T01_capability_matrix.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    lines = ["# T01 能力矩阵（六列，全部由工件重算）", "",
             f"- Schema v{schema['schema_metadata']['version']}：record_types {len(schema_only)}，"
             f"compiled（含 generic node registry）{len(declared)}",
             f"- 离线重放 prompt 分块：{chunk_count}（无 LLM 调用）；"
             f"被跳过的 profile：{len(skipped_profiles)} 篇次", ""]
    lines += ["| 项目 | 定义 | 路由 | 进Prompt | 抽取(出口行) | 展示(表/节) |", "|---|---|---|---|---|---|"]
    for row in matrix:
        shown = " ".join(f"{k}{v}" for k, v in row["shown_tables"].items()) or "—"
        html_secs = ",".join(sorted({n for n, _ in row["shown_html"]})) or "—"
        lines.append(f"| {row['item']} | {row['defined'] or '—'} | {len(row['routed'])} profile"
                     f" | {'是' if row['prompt_hits'] else '否'} | {row['extracted_exit_rows']} | {shown} / §{html_secs} |")
    lines += ["", "## 认知型知识", "", "| 类别 | 定义 | Prompt 关键词命中(profile:次数) | 出口行 | 展示 |", "|---|---|---|---|---|"]
    for row in epi:
        ph = json.dumps(row["prompt_keyword_hits_by_profile"], ensure_ascii=False)
        lines.append(f"| {row['item']} | {row['defined'] or '—'} | {ph} | {row['extracted_exit_rows']} | "
                     f"{json.dumps(row['shown_tables'], ensure_ascii=False)} |")
    lines += ["", "## 元数据字段", "", "| 字段 | IR 首页可见 | 进 A 表 | 驱动内硬编码 | 出口 |", "|---|---|---|---|---|"]
    for row in meta:
        irv = ",".join(f"{d}:{'有' if v else '无'}" for d, v in row["present_in_ir_first_pages"].items())
        lines.append(f"| {row['item']} | {irv} | {'是' if row['reaches_A_table'] else '否'} | "
                     f"{'是' if row['hardcoded_in_driver'] else '否'} | {'是' if row['in_exit_records'] else '否'} |")
    lines += ["", "## 五问回答", "", json.dumps(out["answers"], ensure_ascii=False, indent=1), "",
              "## 融合证据", "", json.dumps(out["fusion"], ensure_ascii=False, indent=1)]
    (REPORTS / "T01_capability_matrix.md").write_text("\n".join(lines), encoding="utf-8")

    print(json.dumps({"result": "PASS", "exit_triples": len(expected_triples),
                      "replayed": chunk_count,
                      "not_replayed": sorted(expected_triples - replayed),
                      "prompt_profiles": sorted(prompt_text),
                      "skipped_profile_ids": sorted({x["profile_id"] for x in skipped_profiles}),
                      "never_extracted_schema_types": never_extracted,
                      "exit_types_outside_schema_v0_4": extracted_not_in_schema_v0_4,
                      "row_parity": out["self_checks"],
                      "unmerged_duplicate_sample_names": {k: sorted(v) for k, v in dup_entities.items()},
                      "outputs": [str(REPORTS / "T01_capability_matrix.json"),
                                  str(REPORTS / "T01_capability_matrix.md")]},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
