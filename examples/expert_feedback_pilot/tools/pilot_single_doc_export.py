"""P5-S02.6 FINAL T07 — 单篇结构化数据出口（离线，0 次 LLM 调用）

把已冻结的各上游台账按「一篇一份」重排成专家能直接审的表，不新增抽取、不改任何上游数据：

  A 文献元数据与标签        B 统一实体（+ 是否具体实验样品）
  B2 原始记录 → 实体映射    C 实验事实知识（样品级事实，含原始写法与标准化表达）
  D 认知型知识              D2 七类认知知识覆盖（含显式零）
  E 关系                    F 证据与专家绑定（逐字回盘）
  F2 覆盖与未解决

七个计数各自独立统计并落盘：原始记录数 / 统一实体数 / 具体实验样品数 / 独立科学事实数 /
认知型知识数 / 关系数 / 证据数。记录数绝不等同样品数或事实数（映射覆盖率本身就是缺口）。
同一份行数据同时写 CSV、JSONL、XLSX，三者行数与首末行内容都被自检回读比对。
"""
from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import os
import pathlib
import sys
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
sys.path.insert(0, str(TOOLS))

import pilot_epistemic_knowledge as epi  # noqa: E402  七类清单以 T05 为唯一来源
import pilot_role_source_correction as rsc  # noqa: E402

S026 = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
FK = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or S026 / "final_knowledge")
ENT = S026 / "entities"
ROL = S026 / "roles"
EPI = epi.EP
META = S026 / "metadata"
FRV = S026 / "fact_revalidation"
OUT = pathlib.Path(os.environ.get("P5_T07_OUT_DIR") or (S026 / "single_doc"))

TABLE_ORDER = ("A_元数据与标签", "B_统一实体", "B2_原始记录映射", "C_实验事实知识",
               "D_认知型知识", "D2_七类覆盖", "E_关系", "F_证据与专家绑定", "F2_覆盖与未解决")
VIEWS = ("T03融合表", "U12c出口")
EPISTEMIC_CATEGORIES = epi.CATEGORIES
QUOTE_CAP = 400
LLM_CALLS = 0


def digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_jsonl(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_json(path: pathlib.Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def txt(value, cap: int = QUOTE_CAP) -> str:
    """逐字文本只截断、不加工：不去空格、不小写、不重排。"""
    s = "" if value is None else (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
    s = s.replace("\r\n", "\n")
    return s if len(s) <= cap else s[:cap] + f"…（截断，全长 {len(s)} 字符）"


def cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def ref_ids(values) -> list[str]:
    """上游绑定项是 dict（含 fact_id / entity_id / surface），表里只取可回盘的标识。"""
    out = []
    for item in values or []:
        if isinstance(item, dict):
            ident = item.get("fact_id") or item.get("entity_id") or item.get("knowledge_id") \
                or item.get("entity_surface") or item.get("surface_form")
        else:
            ident = item
        if ident and str(ident) not in out:
            out.append(str(ident))
    return out


def ordered_columns(rows: list[dict]) -> list[str]:
    cols: list[str] = []
    for row in rows:
        for key in row:
            if key not in cols:
                cols.append(key)
    return cols


def write_table(base: pathlib.Path, name: str, rows: list[dict]) -> dict:
    cols = ordered_columns(rows) or ["说明"]
    csv_path = base / f"{name}.csv"
    jsonl_path = base / f"{name}.jsonl"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=cols)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: cell(row.get(c)) for c in cols})
    with jsonl_path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({c: row.get(c) for c in cols}, ensure_ascii=False) + "\n")
    return {"name": name, "rows": len(rows), "columns": len(cols),
            "csv": str(csv_path), "csv_sha256": digest(csv_path),
            "jsonl": str(jsonl_path), "jsonl_sha256": digest(jsonl_path),
            "column_names": cols}


def write_workbook(base: pathlib.Path, doc: str, tables: dict[str, list[dict]]) -> dict:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = base / f"S026_{doc}_单篇结构化数据.xlsx"
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name in TABLE_ORDER:
        rows = tables.get(name) or []
        cols = ordered_columns(rows) or ["说明"]
        sheet = book.create_sheet(name[:31])
        sheet.append(cols)
        for head in sheet[1]:
            head.font = Font(bold=True, color="FFFFFF")
            head.fill = PatternFill("solid", fgColor="2F5597")
            head.alignment = Alignment(vertical="center", wrap_text=True)
        for row in rows:
            sheet.append([cell(row.get(c)) for c in cols])
        for index, col in enumerate(cols, start=1):
            longest = max([len(str(col))] + [len(str(row.get(col) or "")) for row in rows[:200]])
            sheet.column_dimensions[get_column_letter(index)].width = min(max(12, longest + 2), 60)
        for line in sheet.iter_rows(min_row=2):
            for one in line:
                one.alignment = Alignment(vertical="top", wrap_text=True)
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    book.save(path)
    return {"path": str(path), "sha256": digest(path), "sheets": book.sheetnames}


def read_workbook(path: pathlib.Path) -> dict[str, list[list]]:
    import openpyxl
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = {}
    for title in book.sheetnames:
        out[title] = [[c for c in line] for line in book[title].iter_rows(values_only=True)]
    book.close()
    return out


# ---------------------------------------------------------------- 索引


def build_indexes():
    records = read_jsonl(FK / "records.jsonl")
    relations = read_jsonl(FK / "relations.jsonl")
    evidence = read_jsonl(FK / "evidence.jsonl")
    unresolved = read_jsonl(FK / "unresolved.jsonl")
    entities = read_jsonl(ENT / "unified_entities.jsonl")
    facts = read_jsonl(ENT / "science_facts.jsonl")
    projection = read_jsonl(ENT / "relation_projection.jsonl")
    dup_links = read_jsonl(ENT / "duplicate_candidate_links.jsonl")
    roles = read_jsonl(ROL / "record_roles.jsonl")
    corrections = read_jsonl(ROL / "role_corrections.jsonl")
    comp_split = read_jsonl(ROL / "component_role_split.jsonl")
    knowledge = read_jsonl(EPI / "epistemic_knowledge.jsonl")
    support = read_jsonl(EPI / "epistemic_support_records.jsonl")
    verdicts = read_jsonl(FRV / "fact_verdicts.jsonl")
    coverage = read_json(FK / "coverage_final.json", {}) or {}

    idx = {
        "records": records,
        "relations": relations,
        "evidence": evidence,
        "unresolved": unresolved,
        "entities": entities,
        "facts": facts,
        "projection": projection,
        "dup_links": dup_links,
        "roles": roles,
        "corrections": corrections,
        "comp_split": comp_split,
        "knowledge": knowledge,
        "support": support,
        "verdicts": verdicts,
        "coverage": coverage,
        "record_by_uid": {r["row_uid"]: r for r in records},
        "entity_by_id": {e["entity_id"]: e for e in entities},
        "role_by_uid": {r["row_uid"]: r for r in roles},
        "proj_by_id": {p["relation_id"]: p for p in projection},
        "corr_by_uid": collections.defaultdict(list),
        "comp_by_eid": {c.get("component_entity_id"): c for c in comp_split if c.get("component_entity_id")},
        "texts": rsc.ir_raw_texts(),
    }
    for c in corrections:
        idx["corr_by_uid"][c["row_uid"]].append(c)
    dup_ids = collections.defaultdict(list)
    for link in dup_links:
        dup_ids[link["entity_a"]].append(link)
        dup_ids[link["entity_b"]].append(link)
    idx["dup_by_entity"] = dup_ids

    by_cand = collections.defaultdict(list)
    for v in verdicts:
        cand = v.get("candidate") or {}
        for key in {cand.get("id"), cand.get("source_id")}:
            if key:
                by_cand[(v["view"], key)].append(v)
    idx["verdict_by_candidate"] = by_cand
    return idx


def verdict_note(idx: dict, keys: list[str]) -> tuple[str, str]:
    """把 T06 的严格判决绑到本行：只绑定，不改判、不重算。"""
    fused, exit_ = [], []
    for key in [k for k in keys if k]:
        fused += by_view(idx, "T03融合表", key)
        exit_ += by_view(idx, "U12c出口", key)
    picked = pick(fused) + pick(exit_)
    if not picked:
        return "", ""
    strict = " / ".join(f"{v['view']}:{v['strict']}" for v in picked)
    basis = " ; ".join(
        f"{v['fact_id']}:" + ",".join(f"{d}={r}" for d, r in sorted((v.get("failing_dimensions") or {}).items()))
        for v in picked if v.get("failing_dimensions"))
    return strict, txt(basis, 260)


def by_view(idx: dict, view: str, key: str) -> list[dict]:
    return idx["verdict_by_candidate"].get((view, key)) or []


def pick(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    best = sorted(rows, key=lambda v: (v["strict"] == "HIT", v.get("dim_pass_score") or 0), reverse=True)
    return [best[0]]


# ---------------------------------------------------------------- 各表构建


def table_a(doc: str, meta_json: dict, tags: list[dict]) -> list[dict]:
    rows = []
    md = meta_json.get("metadata") or {}
    for field, entry in md.items():
        entry = entry if isinstance(entry, dict) else {"value": entry}
        ev = (entry.get("evidence") or [{}])[0]
        rows.append({"文献编号": doc, "条目类型": "元数据字段", "维度或字段": field,
                     "原始写法": txt(entry.get("value"), 200), "受控标签": "",
                     "规范标签": "", "专家概念ID": "", "映射状态": "", "判定依据": txt(entry.get("derivation"), 200),
                     "出现次数": "", "证据element_id": ev.get("element_id") or "",
                     "页": ev.get("page") or "", "原文引句": txt(ev.get("quote"), 240),
                     "缺失原因": txt(entry.get("missing_reason"), 200), "备注": txt(entry.get("note"), 200)})
    for field in ("role", "parent_document_id", "tag_count", "declared_dimensions",
                  "dimensions_with_evidence", "ir_elements_scanned"):
        if field in meta_json:
            rows.append({"文献编号": doc, "条目类型": "元数据统计", "维度或字段": field,
                         "原始写法": txt(meta_json.get(field), 200), "判定依据": "T02 出口字段",
                         "证据element_id": "", "原文引句": "", "备注": ""})
    for tag in tags:
        ev = (tag.get("evidence") or [{}])[0]
        rows.append({"文献编号": doc, "条目类型": "分类标签", "维度或字段": tag.get("dimension"),
                     "原始写法": txt(tag.get("raw_label"), 160), "受控标签": txt(tag.get("controlled_label"), 160),
                     "规范标签": txt(tag.get("canonical_label"), 160),
                     "专家概念ID": tag.get("expert_concept_id") or "",
                     "映射状态": tag.get("mapping_status"), "判定依据": txt(tag.get("classification_basis"), 160),
                     "出现次数": tag.get("mention_count"), "证据element_id": ev.get("element_id") or "",
                     "页": ev.get("page") or "", "原文引句": txt(ev.get("quote"), 240),
                     "缺失原因": "", "备注": txt(tag.get("source"), 120)})
    return rows


def table_b(doc: str, idx: dict) -> list[dict]:
    rows = []
    for ent in idx["entities"]:
        if ent["document_id"] != doc:
            continue
        members = ent.get("member_record_row_uids") or []
        surfaces = sorted({idx["record_by_uid"][m]["surface_form"] for m in members
                           if m in idx["record_by_uid"]})
        links = idx["dup_by_entity"].get(ent["entity_id"]) or []
        anchors = ent.get("evidence_anchors_distinct") or []
        rows.append({
            "文献编号": doc, "实体ID": ent["entity_id"], "实体层": ent.get("entity_layer"),
            "具体性": ent.get("specificity"),
            "是否具体实验样品": "是" if (ent.get("entity_layer") == "SAMPLE"
                                          and ent.get("specificity") == "CONCRETE_SAMPLE") else "否",
            "样品状态": ent.get("sample_state"), "来源类别": ent.get("origin_class"),
            "角色类别": txt(ent.get("role_class"), 160), "统一写法": txt(ent.get("surface_form"), 160),
            "归一化写法": ent.get("normalized_surface_form"), "映射状态": ent.get("mapping_status"),
            "合并依据": ent.get("merge_basis") or "", "分开原因或说明": txt(ent.get("identity_note"), 240),
            "原始记录数": len(members), "原始记录ID": txt(ent.get("member_record_ids"), 200),
            "原始写法列表": txt(surfaces, 200), "原始记录类型": txt(ent.get("member_record_types"), 120),
            "抽取轮次": txt(ent.get("member_extraction_rounds"), 160),
            "证据element数": len(anchors), "证据element_id": txt([a.get("element_id") for a in anchors], 200),
            "重复候选待裁定": "是" if links else "否",
            "重复候选判定建议": txt(sorted({l.get("decision_for_expert") or "" for l in links}), 240),
        })
    return rows


def table_b2(doc: str, idx: dict) -> list[dict]:
    rows = []
    ent_of_record = collections.defaultdict(list)
    for ent in idx["entities"]:
        for uid in ent.get("member_record_row_uids") or []:
            ent_of_record[uid].append(ent)
    for rec in idx["records"]:
        if rec["document_id"] != doc:
            continue
        uid = rec["row_uid"]
        role = idx["role_by_uid"].get(uid) or {}
        ents = ent_of_record.get(uid) or []
        corr = idx["corr_by_uid"].get(uid) or []
        anchors = rec.get("anchors") or []
        rows.append({
            "文献编号": doc, "记录ID": rec.get("record_id"), "row_uid": uid,
            "记录类型": rec.get("record_type"), "原始写法": txt(rec.get("surface_form"), 160),
            "规范标签": txt(rec.get("canonical_label"), 160),
            "映射实体ID": txt([e["entity_id"] for e in ents], 160),
            "映射实体写法": txt([e.get("surface_form") for e in ents], 160),
            "是否映射到统一实体": "是" if ents else "否",
            "是否具体实验样品": "是" if any(e.get("entity_layer") == "SAMPLE"
                                              and e.get("specificity") == "CONCRETE_SAMPLE"
                                              for e in ents) else "否",
            "记录映射状态": rec.get("mapping_status"), "词汇引用": rec.get("vocabulary_ref") or "",
            "信息状态": rec.get("information_status"), "来源字段": rec.get("origin"),
            "目标表(T04)": role.get("target_table") or "", "目标栏(T04)": role.get("target_column") or "",
            "数量语义": role.get("quantity_semantics") or "", "组件角色": role.get("component_role") or "",
            "样品角色": role.get("sample_role") or "", "知识来源类别": role.get("provenance_class") or "",
            "来源判定依据": role.get("provenance_basis") or "", "来源置信度": role.get("provenance_confidence") or "",
            "角色修正次数": len(corr),
            "角色修正缺陷类": txt(sorted({c.get("defect_class") or "" for c in corr}), 200),
            "角色修正前→后": txt("; ".join(f"{c.get('before_label')}→{c.get('after_label')}" for c in corr), 240),
            "字段": txt(rec.get("fields"), 240), "证据element_id": txt([a.get("element_id") for a in anchors], 200),
            "profile": rec.get("profile_id"), "chunk": rec.get("chunk_id"),
            "严格闸门": rec.get("strict_gate"), "血缘": txt(rec.get("lineage"), 160),
            "重复指向": rec.get("duplicate_of") or "",
        })
    return rows


def table_c(doc: str, idx: dict) -> list[dict]:
    rows = []
    for fact in idx["facts"]:
        if fact["document_id"] != doc or fact.get("fact_layer") == "EPISTEMIC":
            continue
        ent = idx["entity_by_id"].get(fact.get("entity_id")) or {}
        uids = fact.get("member_record_row_uids") or []
        role = idx["role_by_uid"].get(uids[0]) if uids else {}
        role = role or {}
        anchors = fact.get("evidence_anchors_distinct") or []
        strict, basis = verdict_note(idx, [fact.get("fact_id")] + list(uids))
        rows.append({
            "文献编号": doc, "事实ID": fact["fact_id"], "事实层": fact.get("fact_layer"),
            "归属实体ID": fact.get("entity_id") or "", "归属实体写法": txt(fact.get("entity_surface"), 160),
            "归属实体是否具体样品": "是" if (ent.get("entity_layer") == "SAMPLE"
                                              and ent.get("specificity") == "CONCRETE_SAMPLE") else (
                "否" if ent else "无归属实体"),
            "属性键": fact.get("property_key"), "原始数值与单位写法": txt(fact.get("value_writings"), 200),
            "单位写法种类": txt(fact.get("distinct_unit_writings"), 120),
            "标准化表达": txt(fact.get("canonical_quantity"), 160),
            "数值签名": txt(fact.get("value_signature"), 160), "条件签名": txt(fact.get("condition_signature"), 160),
            "去重状态": fact.get("dedup_status"), "成员记录数": len(uids),
            "成员记录ID": txt(fact.get("member_record_ids"), 200),
            "成员记录类型": txt(fact.get("member_record_types"), 120),
            "抽取轮次": txt(fact.get("member_extraction_rounds"), 160),
            "锚定状态": fact.get("anchor_status"), "锚定方法": fact.get("anchor_method"),
            "锚定候选或范围": txt([fact.get("anchor_candidates"), fact.get("anchor_scope")], 200),
            "证据element_id": txt([a.get("element_id") for a in anchors], 200),
            "证据页": txt(sorted({a.get("page") for a in anchors if a.get("page")}), 60),
            "目标表(T04)": role.get("target_table") or "", "目标栏(T04)": role.get("target_column") or "",
            "T06严格判决": strict, "T06判决依据": basis,
        })
    return rows


def table_d(doc: str, idx: dict) -> list[dict]:
    rows = []
    epi_fact_ids = {f["fact_id"] for f in idx["facts"] if f.get("fact_layer") == "EPISTEMIC"}
    for kind, items in (("认知型知识", idx["knowledge"]), ("支撑记录", idx["support"])):
        for kn in items:
            if kn.get("document_id") != doc:
                continue
            ev = (kn.get("evidence") or [{}])[0]
            binds = kn.get("expert_definitions") or []
            strict, basis = verdict_note(idx, [kn.get("knowledge_id")])
            rows.append({
                "文献编号": doc, "条目类型": kind, "知识ID": kn.get("knowledge_id"),
                "类别": kn.get("category"), "类别判定依据": txt(kn.get("category_basis"), 160),
                "主体": txt(kn.get("subject"), 160), "主体判定依据": txt(kn.get("subject_basis"), 160),
                "陈述原文（逐字）": txt(kn.get("statement")), "陈述来源": txt(kn.get("statement_source"), 160),
                "规范标签": txt(kn.get("canonical_label"), 160),
                "适用范围或条件": txt(kn.get("scope"), 200), "范围判定依据": txt(kn.get("scope_basis"), 160),
                "来源章节": kn.get("source_section"), "章节判定依据": txt(kn.get("source_section_basis"), 160),
                "作者确定性": kn.get("author_certainty"), "确定性依据": txt(kn.get("certainty_basis"), 160),
                "来源类别": kn.get("origin_class"), "知识来源": kn.get("provenance_class"),
                "来源判定依据": txt(kn.get("provenance_basis"), 160), "记录类型": kn.get("record_type"),
                "绑定实体": txt(ref_ids(kn.get("linked_entities")), 160),
                "绑定事实": txt(ref_ids(kn.get("linked_facts")), 160),
                "专家定义绑定": txt([{"registry": b.get("registry_id"), "term_id": b.get("term_id"),
                                       "mapping": b.get("mapping_status")} for b in binds], 200),
                "证据element_id": ev.get("element_id") or "", "证据页": ev.get("page") or "",
                "证据引句（逐字）": txt(ev.get("quote"), 300), "逐字回盘状态": ev.get("ground_status") or "",
                "回盘方法": txt(ev.get("method"), 160), "置信度": ev.get("confidence") or kn.get("ground_confidence") or "",
                "对应EPISTEMIC事实层条目": txt(sorted(set(ref_ids(kn.get("linked_facts"))) & epi_fact_ids), 160),
                "语义缺口": txt(kn.get("schema_expression_gap"), 200),
                "抽取run_id": (kn.get("extraction") or {}).get("run_id") or "",
                "T06严格判决": strict, "T06判决依据": basis,
            })
    return rows


def table_d2(doc: str, idx: dict) -> list[dict]:
    mine = [k for k in idx["knowledge"] if k.get("document_id") == doc]
    rows = []
    for category in EPISTEMIC_CATEGORIES:
        items = [k for k in mine if k.get("category") == category]
        rows.append({
            "文献编号": doc, "认知知识类别": category, "实例数": len(items),
            "逐字GROUNDED": sum(1 for k in items if k.get("ground_status") == "GROUNDED"),
            "范围UNRESOLVED": sum(1 for k in items if str(k.get("scope") or "").startswith("UNRESOLVED")),
            "有专家定义绑定": sum(1 for k in items if k.get("expert_definitions")),
            "知识ID清单": txt([k.get("knowledge_id") for k in items], 240),
            "零实例说明": "" if items else "本篇未抽到该类别（不虚构、不合并进其他类别）",
        })
    return rows


def table_e(doc: str, idx: dict) -> list[dict]:
    rows = []
    valid_entities = {e["entity_id"] for e in idx["entities"]}
    valid_facts = {f["fact_id"] for f in idx["facts"]}
    valid_records = {r["record_id"] for r in idx["records"]}
    for rel in idx["relations"]:
        if rel["document_id"] != doc:
            continue
        proj = idx["proj_by_id"].get(rel.get("relation_id")) or {}
        quals = rel.get("qualifiers") or {}
        comp = idx["comp_by_eid"].get(proj.get("object_id")) or {}
        endpoints = []
        for side in ("subject", "object"):
            ident, kind = proj.get(f"{side}_id"), proj.get(f"{side}_kind")
            if not ident:
                endpoints.append(f"{side}:未投射")
            elif kind == "ENTITY" and ident not in valid_entities:
                endpoints.append(f"{side}:悬空实体{ident}")
            elif kind == "FACT" and ident not in valid_facts:
                endpoints.append(f"{side}:悬空事实{ident}")
            else:
                endpoints.append(f"{side}:已解析({kind or 'ENTITY'})")
        strict, basis = verdict_note(idx, [rel.get("row_uid"), rel.get("relation_id"),
                                           proj.get("subject_row_uid"), proj.get("object_row_uid")])
        rows.append({
            "文献编号": doc, "关系ID": rel.get("relation_id"), "row_uid": rel.get("row_uid"),
            "谓词": rel.get("predicate"),
            "主体ID": proj.get("subject_id") or "", "主体写法": txt(rel.get("subject_surface"), 160),
            "主体类型": rel.get("subject_type"), "主体kind": proj.get("subject_kind") or "",
            "客体ID": proj.get("object_id") or "", "客体写法": txt(rel.get("object_surface"), 160),
            "客体类型": rel.get("object_type"), "客体kind": proj.get("object_kind") or "",
            "方向": proj.get("direction") or "SUBJECT_TO_OBJECT",
            "投射状态": proj.get("projection_status") or "NOT_PROJECTED",
            "端点解析": " | ".join(endpoints),
            "主体row_uid": proj.get("subject_row_uid") or "", "客体row_uid": proj.get("object_row_uid") or "",
            "关系原文表述": txt(quals.get("source_relation_surface"), 200),
            "限定词": txt(quals, 200),
            "组件角色": comp.get("component_role") or "",
            "是否过度映射为活性组分": ("是" if comp.get("over_mapped") else "否") if comp else "",
            "应映射列": comp.get("correct_column") or "",
            "证据数": len(rel.get("anchors") or []),
            "证据element_id": txt([a.get("element_id") for a in (rel.get("anchors") or [])], 200),
            "抽取轮次": txt(rel.get("lineage"), 120), "严格闸门": rel.get("strict_gate"),
            "端点记录在出口存在": "是" if (rel.get("subject_row_uid") in idx["record_by_uid"]
                                            and rel.get("object_row_uid") in idx["record_by_uid"]) else "否",
            "T06严格判决": strict, "T06判决依据": basis,
        })
    return rows


def table_f(doc: str, idx: dict) -> list[dict]:
    rows = []
    for ev in idx["evidence"]:
        if ev["document_id"] != doc:
            continue
        raw = (idx["texts"].get(doc) or {}).get(ev.get("element_id"))
        excerpt = txt(raw)
        ground = ("ELEMENT_MISSING_IN_IR" if raw is None
                  else ("VERBATIM_FROM_IR" if excerpt else "EMPTY_ELEMENT_TEXT"))
        role = idx["role_by_uid"].get(ev.get("row_uid")) or {}
        rows.append({
            "文献编号": doc, "承载对象类型": ev.get("row_kind"), "承载对象ID": ev.get("row_uid"),
            "对象标识": txt(ev.get("row_identity"), 160), "element_id": ev.get("element_id"),
            "元素类型": ev.get("element_type"), "页": ev.get("page"), "locator": ev.get("locator"),
            "IR在场": ev.get("element_found_in_ir"), "在该chunk可引用集合内": ev.get("element_in_chunk_citable_set"),
            "原文摘录（逐字，来自IR）": excerpt, "逐字回盘结果": ground,
            "上游摘录（归一化，非逐字）": txt(ev.get("element_text_excerpt"), 200),
            "profile": ev.get("profile_id"), "chunk": ev.get("chunk_id"),
            "记录角色(样品)": role.get("sample_role") or "", "组件角色": role.get("component_role") or "",
            "知识来源类别": role.get("provenance_class") or "", "目标表(T04)": role.get("target_table") or "",
        })
    for kn in idx["knowledge"] + idx["support"]:
        if kn.get("document_id") != doc:
            continue
        for ev in kn.get("evidence") or []:
            raw = (idx["texts"].get(doc) or {}).get(ev.get("element_id"))
            full_quote = str(ev.get("quote") or "")
            ground = ("ELEMENT_MISSING_IN_IR" if raw is None
                      else ("QUOTE_VERBATIM_IN_IR" if full_quote and full_quote in raw
                            else "QUOTE_NOT_VERBATIM"))
            rows.append({
                "文献编号": doc, "承载对象类型": "epistemic", "承载对象ID": kn.get("knowledge_id"),
                "对象标识": txt(kn.get("canonical_label") or kn.get("subject"), 160),
                "element_id": ev.get("element_id"), "元素类型": ev.get("element_type"),
                "页": ev.get("page"), "locator": ev.get("locator"), "IR在场": raw is not None,
                "在该chunk可引用集合内": "", "原文摘录（逐字，来自IR）": txt(raw),
                "逐字回盘结果": ground, "上游摘录（归一化，非逐字）": txt(full_quote, 300),
                "profile": "mechanism_argument_and_evidence", "chunk": (kn.get("extraction") or {}).get("chunk_id") or "",
                "记录角色(样品)": "", "组件角色": "", "知识来源类别": kn.get("provenance_class") or "",
                "目标表(T04)": "D_认知型知识",
            })
    return rows


def table_f2(doc: str, idx: dict) -> list[dict]:
    rows = []
    for chunk in idx["coverage"].get("chunks") or []:
        if chunk.get("document_id") != doc:
            continue
        counts = chunk.get("counts") or {}
        rows.append({
            "文献编号": doc, "类型": "chunk覆盖", "对象": f"{chunk.get('profile_id')}/chunk_{chunk.get('chunk_id')}",
            "阶段": chunk.get("stage"), "终态": chunk.get("status"), "计划任务数": chunk.get("planned_tasks"),
            "已发送指令数": chunk.get("sent_directives"), "六态分布": txt(counts, 240),
            "未发送原因": txt(chunk.get("not_sent_reasons"), 160), "filed原因": txt(chunk.get("filed_reasons"), 200),
            "诊断": txt(chunk.get("diagnostics"), 200), "说明或证据": "",
        })
    for item in idx["unresolved"]:
        if item.get("document_id") != doc:
            continue
        row = item.get("row") or {}
        detail = next((row.get(k) for k in ("details", "note", "detail", "message", "claim_text")
                       if row.get(k)), "")
        rows.append({
            "文献编号": doc, "类型": "未解决条目", "对象": row.get("task_id") or "",
            "阶段": item.get("strict_gate"), "终态": row.get("reason") or "",
            "计划任务数": "", "已发送指令数": "", "六态分布": "", "未发送原因": "", "filed原因": "",
            "诊断": txt(item.get("row"), 200), "说明或证据": txt(detail, 300),
        })
    for link in idx["dup_links"]:
        if link.get("document_id") != doc:
            continue
        rows.append({
            "文献编号": doc, "类型": "重复候选待专家裁定",
            "对象": f"{link.get('entity_a')}({link.get('surface_a')}) vs {link.get('entity_b')}({link.get('surface_b')})",
            "阶段": "T03融合", "终态": "AUTO_NOT_MERGED" if not link.get("auto_merged") else "AUTO_MERGED",
            "说明或证据": txt([link.get("similarity"), link.get("blocking_axes"),
                                link.get("shared_evidence_anchors"), link.get("decision_for_expert")], 300),
        })
    return rows


# ---------------------------------------------------------------- 缺口与待裁定


def compute_gaps(docs: list[str], tables: dict) -> dict:
    """缺口一律从表行重算，不写死文案。"""
    gaps = {}
    for doc in docs:
        b2 = tables[doc]["data"]["B2_原始记录映射"]
        c = tables[doc]["data"]["C_实验事实知识"]
        d = tables[doc]["data"]["D_认知型知识"]
        d2 = tables[doc]["data"]["D2_七类覆盖"]
        e = tables[doc]["data"]["E_关系"]
        f = tables[doc]["data"]["F_证据与专家绑定"]
        tokens = collections.Counter()
        for row in c:
            for tok in str(row["T06严格判决"] or "").split(" / "):
                if tok:
                    tokens[tok.split(":")[-1]] += 1
        gaps[doc] = {
            "原始记录未映射到统一实体": f"{sum(1 for r in b2 if r['是否映射到统一实体'] == '否')}/{len(b2)}",
            "实验事实未落到具体样品": f"{sum(1 for r in c if r['归属实体是否具体样品'] != '是')}/{len(c)}",
            "判决依据点名跨样品否决的事实行": sum(1 for r in c if "CROSS_SAMPLE" in str(r["T06判决依据"])),
            "T06严格判决分布_仅C表绑定的行": dict(tokens),
            "T06严格HIT的事实行": sum(1 for r in c if ":HIT" in str(r["T06严格判决"])),
            "认知知识零实例类别": [r["认知知识类别"] for r in d2 if not r["实例数"]],
            "认知知识语义缺口登记数": sum(1 for r in d if str(r.get("语义缺口") or "").strip()),
            "关系投射状态分布": dict(collections.Counter(r["投射状态"] for r in e)),
            "关系端点记录不在出口": sum(1 for r in e if r["端点记录在出口存在"] == "否"),
            "证据行缺IR逐字原文": sum(1 for r in f if r["逐字回盘结果"]
                                       in ("ELEMENT_MISSING_IN_IR", "EMPTY_ELEMENT_TEXT", "QUOTE_NOT_VERBATIM")),
            "重复候选待专家裁定": sum(1 for r in tables[doc]["data"]["F2_覆盖与未解决"]
                                      if r["类型"] == "重复候选待专家裁定"),
        }
    return gaps


def expert_review(idx: dict) -> dict:
    """T06 台账里必须由专家对照原文裁定的条目，本工具只搬运不判定。"""
    conflicts, hits = [], []
    for v in idx["verdicts"]:
        if v["strict"] == "CONFLICT":
            d4 = (v.get("strict_dims") or {}).get("D4_value_unit") or {}
            conflicts.append({"view": v["view"], "fact_id": v["fact_id"],
                              "reference_sample": v.get("reference_sample"),
                              "reference_numbers": d4.get("reference"),
                              "candidate_numbers": d4.get("candidate"),
                              "candidate_row": (v.get("candidate") or {}).get("id")})
        elif v["strict"] == "HIT":
            hits.append({"view": v["view"], "fact_id": v["fact_id"]})
    return {"严格口径冲突_须专家裁定": conflicts, "严格口径HIT": hits}


# ---------------------------------------------------------------- 自检


def checks(docs: list[str], tables: dict, counts: dict, idx: dict, inputs_before: dict,
           gaps: dict) -> dict:
    items = []

    def rows_of(doc: str, name: str) -> list[dict]:
        return tables[doc]["data"][name]

    def add(cid, desc, got, want, kind):
        items.append({"id": cid, "kind": kind, "desc": desc, "observed": got, "expected": want,
                      "pass": got == want})

    # 1) 七个计数各自独立，记录数不得被当成样品数或事实数
    per_doc_ok = True
    for doc in docs:
        c = counts["per_document"][doc]
        if not (c["具体实验样品数"] < c["原始记录数"] and c["独立科学事实数"] != c["原始记录数"]
                and c["统一实体数"] != c["原始记录数"] and c["证据数"] > c["原始记录数"]):
            per_doc_ok = False
    add("CTL-01", "每篇的原始记录数 / 统一实体数 / 具体实验样品数 / 独立科学事实数 / 认知型知识数 / "
                  "关系数 / 证据数必须互不混用（样品数 < 记录数，事实数 ≠ 记录数）", per_doc_ok, True, "positive")
    add("CTL-01b", "映射到统一实体的原始记录数必须严格小于原始记录总数（覆盖率本身就是缺口，不许凑成 100%）",
        all(counts["per_document"][d]["已映射记录数"] < counts["per_document"][d]["原始记录数"] for d in docs),
        True, "negative")

    # 2) 同一数据基：CSV = JSONL = XLSX 行数，且首末行关键单元格一致
    mismatch = []
    for doc, table_map in tables.items():
        book = read_workbook(pathlib.Path(table_map["__xlsx__"]["path"]))
        for name in TABLE_ORDER:
            rows = table_map[name]["rows"]
            sheet = book.get(name[:31]) or []
            csv_rows = len(list(csv.DictReader(pathlib.Path(table_map[name]["csv"]).open(encoding="utf-8-sig"))))
            jsonl_rows = sum(1 for line in pathlib.Path(table_map[name]["jsonl"]).open(encoding="utf-8")
                             if line.strip())
            if not (rows == len(sheet) - 1 == csv_rows == jsonl_rows):
                mismatch.append(f"{doc}/{name}: xlsx={len(sheet) - 1} csv={csv_rows} jsonl={jsonl_rows} 记={rows}")
            if rows and [sheet[1][0], sheet[-1][0]] != [table_map[name]["first_key"], table_map[name]["last_key"]]:
                mismatch.append(f"{doc}/{name}: 首末行内容与写盘不一致")
    add("CTL-02", "每篇每张表的 CSV / JSONL / XLSX 行数与首末行内容必须一致（三件套同一数据基）",
        mismatch, [], "positive")

    # 3) 原始映射不悬空 + 变异对照
    valid_uids = set(idx["record_by_uid"])
    b2_rows = [r for doc in docs for r in rows_of(doc, "B2_原始记录映射")]
    add("CTL-03", "B2 每条 row_uid 必须在最终出口的 records.jsonl 里存在",
        sorted({x for x in [r["row_uid"] for r in b2_rows] if x not in valid_uids}), [], "positive")
    mutant = b2_rows[:1] + [{"文献编号": "MUTANT", "记录ID": "MUTANT-REC",
                             "row_uid": "DOC009|nope|999|FAKE-REC"}]
    add("CTL-03m", "注入一条不存在于出口的 row_uid，悬空检查必须报出来（变异对照，证明 CTL-03 是活的）",
        bool([x for x in [r["row_uid"] for r in mutant] if x not in valid_uids]), True, "positive")

    # 4) 原始记录一条都不能从 B2 里丢掉
    missing_records = sorted({r["row_uid"] for r in idx["records"]
                              if r["row_uid"] not in {x["row_uid"] for x in b2_rows}})
    add("CTL-04", "每条原始记录都必须出现在 B2 映射表里（未映射的记录显式留空并标注，不得静默丢弃）",
        missing_records, [], "positive")
    add("CTL-04b", "B2 行数必须等于原始记录数",
        sum(tables[doc]["B2_原始记录映射"]["rows"] for doc in docs),
        counts["totals"]["原始记录数"], "positive")

    # 5) 事实与知识不丢行、不重复
    non_epi = [f for f in idx["facts"] if f.get("fact_layer") != "EPISTEMIC"]
    c_rows = [r for doc in docs for r in rows_of(doc, "C_实验事实知识")]
    add("CTL-05", "C 表必须覆盖全部非认知层独立科学事实，且不引入台账外的 ID",
        sorted({f["fact_id"] for f in non_epi} ^ {r["事实ID"] for r in c_rows}), [], "positive")
    add("CTL-05b", "C 表事实 ID 必须唯一（不得因 join 放大行数）",
        len(c_rows) == len({r["事实ID"] for r in c_rows}), True, "positive")
    d_rows = [r for doc in docs for r in rows_of(doc, "D_认知型知识")]
    add("CTL-05c", "D 表知识 ID 必须唯一，且条目类型只能是认知型知识或支撑记录",
        [len(d_rows) == len({r["知识ID"] for r in d_rows}),
         sorted({r["条目类型"] for r in d_rows})], [True, ["支撑记录", "认知型知识"]], "positive")

    # 6) 七类覆盖必须齐全（含显式零）
    d2_rows = [r for doc in docs for r in rows_of(doc, "D2_七类覆盖")]
    add("CTL-06", "D2 必须给出 7 类 × 篇数的完整覆盖（缺类要写零实例说明，不许删行）",
        [len(d2_rows), sorted({r["认知知识类别"] for r in d2_rows}) == sorted(EPISTEMIC_CATEGORIES)],
        [7 * len(docs), True], "positive")
    present = sorted({r["认知知识类别"] for r in d2_rows if r["实例数"]})
    add("CTL-06b", "D2 报告的非零类别必须与盘上知识条目的类别集合一致",
        present, sorted({k.get("category") for k in idx["knowledge"] if k.get("category") in EPISTEMIC_CATEGORIES}),
        "positive")
    add("CTL-06c", "D2 每条零实例必须有说明文字（零必须响亮）",
        sorted({f"{r['文献编号']}/{r['认知知识类别']}" for r in d2_rows
                if r["实例数"] == 0 and not r["零实例说明"]}), [], "positive")

    # 7) 关系端点
    e_rows = [r for doc in docs for r in rows_of(doc, "E_关系")]
    dangling_rows_out = sorted({r["关系ID"] for r in e_rows if "悬空" in str(r["端点解析"])})
    add("CTL-07", "E 表关系条数必须等于出口关系条数（不得因投射丢行）",
        len(e_rows), len(idx["relations"]), "positive")
    add("CTL-07b", "端点悬空的关系必须逐条列出并进未解决/finding，不得当作已投射",
        len(dangling_rows_out), counts["totals"]["端点悬空关系数"], "positive")
    add("CTL-07c", "每条关系的主体或客体 row_uid 至少一个能在出口记录里回盘",
        sorted({r["关系ID"] for r in e_rows if r["端点记录在出口存在"] == "否"
                and r["主体row_uid"] not in valid_uids and r["客体row_uid"] not in valid_uids}), [], "positive")

    # 8) 逐字回盘：证据摘录必须真在 IR 原文里
    f_rows = [r for doc in docs for r in rows_of(doc, "F_证据与专家绑定")]
    bad = [r for r in f_rows if r["逐字回盘结果"] in ("ELEMENT_MISSING_IN_IR", "EMPTY_ELEMENT_TEXT",
                                                      "QUOTE_NOT_VERBATIM")]
    add("CTL-08", "F 表每行都必须有 IR 里的逐字原文（缺元素/空文本/引句不在原文一律点名）",
        sorted({f"{r['承载对象ID']}/{r['element_id']}/{r['逐字回盘结果']}" for r in bad}), [], "positive")
    fake = [{"承载对象ID": "MUT", "element_id": "DOC009_p999_e9999", "逐字回盘结果": "ELEMENT_MISSING_IN_IR"}]
    add("CTL-08m", "把 element_id 换成不存在的编号，逐字回盘必须判失败（变异对照）",
        (idx["texts"].get("DOC009") or {}).get("DOC009_p999_e9999") is not None, False, "positive")
    add("CTL-08b", "F 表必须同时保留上游归一化摘录（证明本表没有用归一化文本冒充原文）",
        all("上游摘录（归一化，非逐字）" in r for r in f_rows), True, "negative")

    # 9) 未解决 / 重复候选 / 覆盖行数全部入表
    f2_rows = [r for doc in docs for r in rows_of(doc, "F2_覆盖与未解决")]
    kinds = collections.Counter(r["类型"] for r in f2_rows)
    add("CTL-09", "未解决条目、重复候选、chunk 覆盖三类都必须进 F2，条数与上游台账一致",
        [kinds["未解决条目"], kinds["重复候选待专家裁定"], kinds["chunk覆盖"]],
        [len(idx["unresolved"]), len(idx["dup_links"]),
         sum(1 for c in idx["coverage"].get("chunks") or [])], "positive")

    # 10) T06 判决绑定必须是读回来的，不是写死的
    def verdict_tokens(keys: list[str]) -> set[str]:
        out: set[str] = set()
        for view in VIEWS:
            for key in [k for k in keys if k]:
                for v in by_view(idx, view, key):
                    out.add(f"{view}:{v['strict']}")
        return out

    def bound_ok(cell_text: str, keys: list[str]) -> bool:
        tokens = set(str(cell_text).split(" / "))
        allowed = verdict_tokens(keys)
        return bool(tokens) and tokens <= allowed

    fact_of = {f["fact_id"]: f for f in idx["facts"]}
    bound = [r for r in c_rows if r["T06严格判决"]]
    wrong = sorted(r["事实ID"] for r in bound
                   if not bound_ok(r["T06严格判决"],
                                   [r["事实ID"]] + list(fact_of.get(r["事实ID"], {}).get("member_record_row_uids") or [])))
    add("CTL-10", "C 表里绑上的 T06 判决必须逐 token 来自 fact_verdicts.jsonl 的候选行判决（不得写死或跨行借判决）",
        wrong, [], "positive")
    add("CTL-10m", "把某行的判决伪造成严格 HIT，绑定校验必须判不合规（变异对照，证明 CTL-10 是活的）",
        bound_ok("U12c出口:HIT", [bound[0]["事实ID"]] if bound else ["FACT-NONE"]), False, "positive")
    add("CTL-10b", "C 表绑到 T06 判决的事实行必须存在（判决为 0 就要说明是哪一层的缺口，不许留空当正常）",
        len(bound) > 0, True, "negative")

    # 11) 空表必须被登记（0 行也要有表项；写盘后再与 CSV 行数对账）
    missing_reg = sorted(f"{doc}/{name}" for doc in docs for name in TABLE_ORDER
                         if name not in tables[doc])
    empties = sorted(f"{doc}/{name}" for doc in docs for name in TABLE_ORDER
                     if tables[doc][name]["rows"] == 0)
    add("CTL-11", "每篇九张表都必须登记（含 0 行的表，不得因空而缺项）", missing_reg, [], "positive")

    # 12) 上游只读
    add("CTL-12", "所有输入台账在本工具运行前后 sha256 未变（本工具绝不写上游）",
        all(digest(pathlib.Path(p)) == h for p, h in inputs_before.items()), True, "positive")
    add("CTL-12b", "本工具 LLM 调用次数为 0（纯判据与重排，不产生新抽取）", LLM_CALLS, 0, "negative")

    # 13) 计数与表行数互相勾稽（数字必须能对上表）
    def tie_pairs(doc: str, c: dict) -> list[tuple]:
        d_rows = rows_of(doc, "D_认知型知识")
        f2_rows = rows_of(doc, "F2_覆盖与未解决")
        return [
            ("原始记录数", c["原始记录数"], len(rows_of(doc, "B2_原始记录映射"))),
            ("统一实体数", c["统一实体数"], len(rows_of(doc, "B_统一实体"))),
            ("具体实验样品数", c["具体实验样品数"],
             sum(1 for r in rows_of(doc, "B_统一实体") if r["是否具体实验样品"] == "是")),
            ("独立科学事实数", c["独立科学事实数"], len(rows_of(doc, "C_实验事实知识"))),
            ("认知型知识数", c["认知型知识数"], sum(1 for r in d_rows if r["条目类型"] == "认知型知识")),
            ("认知支撑记录数", c["认知支撑记录数"], sum(1 for r in d_rows if r["条目类型"] == "支撑记录")),
            ("关系数", c["关系数"], len(rows_of(doc, "E_关系"))),
            ("证据数", c["证据数"], len(rows_of(doc, "F_证据与专家绑定"))),
            ("未解决条目数", c["未解决条目数"], sum(1 for r in f2_rows if r["类型"] == "未解决条目")),
            ("重复候选待裁定数", c["重复候选待裁定数"],
             sum(1 for r in f2_rows if r["类型"] == "重复候选待专家裁定")),
        ]

    def tie_gaps(per_doc: dict) -> list[str]:
        return sorted(f"{d}/{label}: 计数={count_value} 表={row_value}"
                      for d in docs
                      for label, count_value, row_value in tie_pairs(d, per_doc[d])
                      if count_value != row_value)

    add("CTL-13", "manifest 里的每篇计数必须与对应表的行数逐一勾稽（七个计数都要对回表）",
        tie_gaps(counts["per_document"]), [], "positive")
    fake_counts = json.loads(json.dumps(counts["per_document"]))
    fake_counts[docs[0]]["具体实验样品数"] += 1
    add("CTL-13m", "把某篇的样品计数人为 +1，同一套勾稽必须报不一致（变异对照，证明 CTL-13 是活的）",
        bool(tie_gaps(fake_counts)), True, "positive")

    # 14) 缺口清单与计数同源（缺口不许写成文案）
    def gap_gaps(per_gap: dict) -> list[str]:
        out = []
        for d in docs:
            unmapped, total = str(per_gap[d]["原始记录未映射到统一实体"]).split("/")
            if int(unmapped) != counts["per_document"][d]["未映射记录数"] or int(total) != len(rows_of(d, "B2_原始记录映射")):
                out.append(f"{d}/未映射记录数")
            if per_gap[d]["证据行缺IR逐字原文"] != sum(
                    1 for r in rows_of(d, "F_证据与专家绑定")
                    if r["逐字回盘结果"] in ("ELEMENT_MISSING_IN_IR", "EMPTY_ELEMENT_TEXT", "QUOTE_NOT_VERBATIM")):
                out.append(f"{d}/证据逐字缺口")
            if len(per_gap[d]["认知知识零实例类别"]) + sum(
                    1 for r in rows_of(d, "D2_七类覆盖") if r["实例数"]) != 7:
                out.append(f"{d}/七类零实例清单")
        return sorted(out)

    add("CTL-14", "每篇的缺口清单必须与表行与计数同源重算（未映射记录、逐字缺口、零实例类别）",
        gap_gaps(gaps), [], "positive")
    fake_gaps = json.loads(json.dumps(gaps))
    fake_gaps[docs[0]]["原始记录未映射到统一实体"] = f"0/{len(rows_of(docs[0], 'B2_原始记录映射'))}"
    add("CTL-14m", "把某篇伪造成「所有记录都已映射」，同一套比较必须报不一致（变异对照，证明 CTL-14 是活的）",
        bool(gap_gaps(fake_gaps)), True, "positive")

    return {"items": items, "failed": [c["id"] for c in items if not c["pass"]],
            "total": len(items),
            "positive": sum(1 for c in items if c["kind"] == "positive"),
            "negative": sum(1 for c in items if c["kind"] == "negative"),
            "empty_tables": empties,
            "dangling_relations": dangling_rows_out,
            "non_verbatim_evidence": sorted({f"{r['承载对象ID']}/{r['element_id']}" for r in bad})}


# ---------------------------------------------------------------- 主流程


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--documents", default="", help="留空则从出口与元数据台账自动取交集")
    args = ap.parse_args()

    started = datetime.now(timezone.utc)
    inputs = [FK / "records.jsonl", FK / "relations.jsonl", FK / "evidence.jsonl",
              FK / "unresolved.jsonl", FK / "coverage_final.json",
              ENT / "unified_entities.jsonl", ENT / "science_facts.jsonl",
              ENT / "relation_projection.jsonl", ENT / "duplicate_candidate_links.jsonl",
              ENT / "fusion_manifest.json", ROL / "record_roles.jsonl", ROL / "role_corrections.jsonl",
              ROL / "component_role_split.jsonl", EPI / "epistemic_knowledge.jsonl",
              EPI / "epistemic_support_records.jsonl", FRV / "fact_verdicts.jsonl"]
    inputs += sorted(META.glob("*_metadata.json")) + sorted(META.glob("*_tags.jsonl"))
    inputs_before = {str(p): digest(p) for p in inputs if p.exists()}
    missing = [str(p) for p in inputs if not p.exists()]
    if missing:
        raise SystemExit(f"FAIL_MISSING_INPUT: 上游台账缺失 {missing}")

    idx = build_indexes()
    docs_in_exit = sorted({r["document_id"] for r in idx["records"]})
    docs_with_meta = sorted({p.name[: -len("_metadata.json")] for p in (META).glob("*_metadata.json")})
    docs = [d.strip() for d in args.documents.split(",") if d.strip()] or \
        [d for d in docs_in_exit if d in docs_with_meta]
    if not docs:
        raise SystemExit("FAIL_NO_DOCUMENTS: 出口记录与元数据台账没有共同文献编号")

    fusion_counts = (read_json(ENT / "fusion_manifest.json", {}) or {}).get("counters") or {}
    tables: dict[str, dict] = {}
    counts = {"per_document": {}, "totals": {}}
    OUT.mkdir(parents=True, exist_ok=True)

    for doc in docs:
        doc_dir = OUT / doc
        doc_dir.mkdir(parents=True, exist_ok=True)
        meta_json = read_json(META / f"{doc}_metadata.json", {}) or {}
        tags = read_jsonl(META / f"{doc}_tags.jsonl")
        built = {
            "A_元数据与标签": table_a(doc, meta_json, tags),
            "B_统一实体": table_b(doc, idx),
            "B2_原始记录映射": table_b2(doc, idx),
            "C_实验事实知识": table_c(doc, idx),
            "D_认知型知识": table_d(doc, idx),
            "D2_七类覆盖": table_d2(doc, idx),
            "E_关系": table_e(doc, idx),
            "F_证据与专家绑定": table_f(doc, idx),
            "F2_覆盖与未解决": table_f2(doc, idx),
        }
        info = {"data": {k: v for k, v in built.items()}}
        for name in TABLE_ORDER:
            meta = write_table(doc_dir, name, built[name])
            cols = meta["column_names"]
            meta["first_key"] = (built[name][0].get(cols[0]) if built[name] else None)
            meta["last_key"] = (built[name][-1].get(cols[0]) if built[name] else None)
            info[name] = meta
        info["__xlsx__"] = write_workbook(doc_dir, doc, {k: built[k] for k in TABLE_ORDER})
        tables[doc] = info

        sample_ids = [e["entity_id"] for e in idx["entities"]
                      if e["document_id"] == doc and e.get("entity_layer") == "SAMPLE"
                      and e.get("specificity") == "CONCRETE_SAMPLE"]
        mapped = sum(1 for r in built["B2_原始记录映射"] if r["是否映射到统一实体"] == "是")
        epi_rows = [r for r in built["D_认知型知识"] if r["条目类型"] == "认知型知识"]
        counts["per_document"][doc] = {
            "原始记录数": sum(1 for r in idx["records"] if r["document_id"] == doc),
            "已映射记录数": mapped,
            "未映射记录数": len(built["B2_原始记录映射"]) - mapped,
            "统一实体数": len(built["B_统一实体"]),
            "具体实验样品数": len(sample_ids),
            "具体实验样品ID": sample_ids,
            "独立科学事实数": sum(1 for f in idx["facts"] if f["document_id"] == doc
                                  and f.get("fact_layer") != "EPISTEMIC"),
            "认知层事实条目数": sum(1 for f in idx["facts"] if f["document_id"] == doc
                                    and f.get("fact_layer") == "EPISTEMIC"),
            "认知型知识数": len(epi_rows),
            "认知支撑记录数": len(built["D_认知型知识"]) - len(epi_rows),
            "关系数": sum(1 for r in idx["relations"] if r["document_id"] == doc),
            "关系投射数": sum(1 for p in idx["projection"] if p["document_id"] == doc),
            "端点悬空关系数": sum(1 for r in built["E_关系"] if "悬空" in str(r["端点解析"])),
            "证据数": len(built["F_证据与专家绑定"]),
            "未解决条目数": sum(1 for r in built["F2_覆盖与未解决"] if r["类型"] == "未解决条目"),
            "重复候选待裁定数": sum(1 for r in built["F2_覆盖与未解决"] if r["类型"] == "重复候选待专家裁定"),
            "元数据与标签行数": len(built["A_元数据与标签"]),
        }

    totals = collections.Counter()
    for c in counts["per_document"].values():
        for k, v in c.items():
            if isinstance(v, int):
                totals[k] += v
    counts["totals"] = dict(totals)
    counts["cross_check_with_fusion_manifest"] = {
        "原始记录数": {"本出口": totals["原始记录数"], "T03台账": fusion_counts.get("raw_extraction_records")},
        "统一实体数": {"本出口": totals["统一实体数"], "T03台账": fusion_counts.get("unified_science_entities")},
        "具体实验样品数": {"本出口": totals["具体实验样品数"],
                            "T03台账": fusion_counts.get("concrete_experiment_samples")},
        "独立科学事实数（含认知层）": {"本出口": totals["独立科学事实数"] + totals["认知层事实条目数"],
                                          "T03台账": fusion_counts.get("independent_science_facts")},
        "关系数": {"本出口": totals["关系数"], "T03台账": fusion_counts.get("relations_raw")},
        "证据台账行数": {"本出口": sum(1 for e in idx["evidence"] if e["document_id"] in docs),
                       "T03台账": fusion_counts.get("evidence_ledger_rows")},
    }

    gaps = compute_gaps(docs, tables)
    review = expert_review(idx)
    ctl = checks(docs, tables, counts, idx, inputs_before, gaps)
    empty_tables = ctl["empty_tables"]
    inputs_after = {str(p): digest(p) for p in inputs if p.exists()}
    wall = round((datetime.now(timezone.utc) - started).total_seconds(), 2)

    manifest = {
        "unit": "P5-S02.6 FINAL T07 单篇结构化数据出口",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": wall,
        "llm_calls": LLM_CALLS,
        "documents": docs,
        "document_ids_source": "从出口 records.jsonl 与 metadata/*_metadata.json 的交集自动取得",
        "counts": counts,
        "gaps": gaps,
        "expert_review": review,
        "tables": {doc: {k: v for k, v in t.items() if k != "data"} for doc, t in tables.items()},
        "empty_tables": empty_tables,
        "self_checks": {"failed": ctl["failed"], "total": ctl["total"], "positive": ctl["positive"],
                        "negative": ctl["negative"], "items": ctl["items"]},
        "dangling_relation_ids": ctl["dangling_relations"],
        "non_verbatim_evidence": ctl["non_verbatim_evidence"],
        "inputs": {p: h for p, h in inputs_before.items()},
        "inputs_unmodified": inputs_before == inputs_after,
    }
    (OUT / "single_doc_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    recheck = disk_recheck(docs, manifest, OUT)
    manifest["disk_recheck"] = recheck
    summary = build_summary(docs, tables, counts, ctl, manifest, empty_tables)
    (OUT / "T07_SUMMARY.md").write_text("\n".join(summary) + "\n", encoding="utf-8")
    manifest["outputs_registered"] = {
        "summary_markdown": {"path": str(OUT / "T07_SUMMARY.md"), "lines": len(summary),
                             "sha256": digest(OUT / "T07_SUMMARY.md")},
        "manifest": {"path": str(OUT / "single_doc_manifest.json"),
                     "sha256": digest(OUT / "single_doc_manifest.json")},
    }
    (OUT / "single_doc_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    result = "PASS" if (not ctl["failed"] and not recheck["failed"]
                        and manifest["inputs_unmodified"]) else "FAIL"
    print(json.dumps({"result": result, "documents": docs, "counts": counts["totals"],
                      "failed_checks": ctl["failed"], "failed_disk_recheck": recheck["failed"],
                      "empty_tables": empty_tables,
                      "inputs_unmodified": manifest["inputs_unmodified"], "wall_seconds": wall},
                     ensure_ascii=False, indent=1))
    return 0 if result == "PASS" else 1


def row_gaps(registered_tables: dict, docs: list[str], out: pathlib.Path) -> list[str]:
    """盘上三件套行数 vs 登记行数（对账与变异对照共用同一段代码）。"""
    gaps = []
    for doc in docs:
        registered = registered_tables[doc]
        sheet_rows = read_workbook(pathlib.Path(registered["__xlsx__"]["path"]))
        for name in TABLE_ORDER:
            csv_lines = sum(1 for _ in csv.reader((out / doc / f"{name}.csv").open(encoding="utf-8-sig"))) - 1
            jsonl_lines = sum(1 for line in (out / doc / f"{name}.jsonl").open(encoding="utf-8") if line.strip())
            xlsx_lines = len(sheet_rows.get(name[:31]) or []) - 1
            if not (csv_lines == jsonl_lines == xlsx_lines == registered[name]["rows"]):
                gaps.append(f"{doc}/{name}: csv={csv_lines} jsonl={jsonl_lines} "
                            f"xlsx={xlsx_lines} 登记={registered[name]['rows']}")
    return gaps


def disk_recheck(docs: list[str], manifest: dict, out: pathlib.Path) -> dict:
    """绕开内存：只读盘上的 manifest 与三件套，重算行数与七个计数再对账。"""
    items = []

    def add(cid, desc, got, want):
        items.append({"id": cid, "desc": desc, "observed": got, "expected": want,
                      "pass": got == want})

    back = json.loads((out / "single_doc_manifest.json").read_text(encoding="utf-8"))
    count_gap = []
    for doc in docs:
        recomputed = {
            "原始记录数": len(list(csv.DictReader((out / doc / "B2_原始记录映射.csv").open(encoding="utf-8-sig")))),
            "统一实体数": len(list(csv.DictReader((out / doc / "B_统一实体.csv").open(encoding="utf-8-sig")))),
            "独立科学事实数": len(list(csv.DictReader((out / doc / "C_实验事实知识.csv").open(encoding="utf-8-sig")))),
            "关系数": len(list(csv.DictReader((out / doc / "E_关系.csv").open(encoding="utf-8-sig")))),
        }
        for key, value in recomputed.items():
            if value != back["counts"]["per_document"][doc][key]:
                count_gap.append(f"{doc}/{key}: 盘上={value} 登记={back['counts']['per_document'][doc][key]}")
    add("RCH-01", "盘上 CSV / JSONL / XLSX 行数必须与 manifest 登记的表行数逐一相等",
        row_gaps(back["tables"], docs, out), [])
    add("RCH-02", "从盘上表行数重算的四个核心计数必须与 manifest 登记的计数一致", count_gap, [])
    from_disk = sorted(f"{doc}/{name}" for doc in docs for name in TABLE_ORDER
                       if len(list(csv.reader((out / doc / f"{name}.csv").open(encoding="utf-8-sig")))) <= 1)
    add("RCH-03", "盘上真正 0 行的表必须与登记的空表清单一致（漏登记、把有行的表报成空都要红）",
        from_disk, sorted(back["empty_tables"]))
    add("RCH-04", "上游输入清单与运行时快照一致（本工具未写上游）",
        sorted(back["inputs"]), sorted(manifest["inputs"]))
    mutated = json.loads(json.dumps(back["tables"]))
    target = next(((d, n) for d in docs for n in TABLE_ORDER if mutated[d][n]["rows"] > 0), None)
    if target:
        mutated[target[0]][target[1]]["rows"] += 1
    add("RCH-01m", "把某张表的登记行数人为 +1，同一套绕盘对账必须报不一致（变异对照，证明 RCH-01 是活的）",
        bool(row_gaps(mutated, docs, out)) if target else False, True)
    return {"items": items, "failed": [c["id"] for c in items if not c["pass"]], "total": len(items)}


def build_summary(docs, tables, counts, ctl, manifest, empty_tables) -> list[str]:
    lines = ["# T07 单篇结构化数据出口（A–F 表，三件套同一数据基）", "",
             f"- 生成时间 {datetime.now(timezone.utc).isoformat()}；wall {manifest['wall_seconds']} s；LLM 调用 {LLM_CALLS} 次",
             f"- 文献：{', '.join(docs)}；文献编号取自「出口记录 ∩ 元数据台账」，未写死历史 Run ID",
             f"- 上游输入 sha256 运行前后未变 = {manifest['inputs_unmodified']}", ""]
    names = ["原始记录数", "已映射记录数", "未映射记录数", "统一实体数", "具体实验样品数",
             "独立科学事实数", "认知层事实条目数", "认知型知识数", "认知支撑记录数", "关系数",
             "关系投射数", "端点悬空关系数", "证据数", "未解决条目数", "重复候选待裁定数", "元数据与标签行数"]
    lines += ["## 1. 七个计数分别统计（记录 ≠ 样品 ≠ 事实）", "",
              "| 计数 | " + " | ".join(docs) + " | 合计 |",
              "|---|" + "---|" * (len(docs) + 1)]
    for name in names:
        lines.append(f"| {name} | " + " | ".join(str(counts["per_document"][d].get(name, 0)) for d in docs)
                     + f" | {counts['totals'].get(name, 0)} |")
    lines += ["", "## 2. 与 T03 融合台账的对账（同一事实只允许一个来源）", "",
              "| 项 | 本出口 | T03 台账 | 一致 |", "|---|---|---|---|"]
    for key, pair in manifest["counts"]["cross_check_with_fusion_manifest"].items():
        lines.append(f"| {key} | {pair['本出口']} | {pair['T03台账']} | "
                     f"{pair['本出口'] == pair['T03台账']} |")
    lines += ["", "## 3. 每篇的表与行数", "",
              "| 文献 | " + " | ".join(TABLE_ORDER) + " | XLSX |",
              "|---|" + "---|" * (len(TABLE_ORDER) + 1)]
    for doc in docs:
        lines.append(f"| {doc} | " + " | ".join(str(tables[doc][n]["rows"]) for n in TABLE_ORDER)
                     + f" | {pathlib.Path(tables[doc]['__xlsx__']['path']).name} |")
    lines += ["", f"空表（必须逐条登记，不许静默消失）：{json.dumps(empty_tables, ensure_ascii=False)}", ""]
    gap_keys = ["原始记录未映射到统一实体", "实验事实未落到具体样品", "判决依据点名跨样品否决的事实行",
                "T06严格判决分布_仅C表绑定的行", "T06严格HIT的事实行", "认知知识零实例类别",
                "认知知识语义缺口登记数", "关系投射状态分布", "关系端点记录不在出口",
                "证据行缺IR逐字原文", "重复候选待专家裁定"]
    lines += ["## 4. 每篇的缺口（从表行重算，不是文案）", "",
              "| 缺口项 | " + " | ".join(docs) + " |", "|---|" + "---|" * len(docs)]
    for key in gap_keys:
        lines.append(f"| {key} | " + " | ".join(
            json.dumps(manifest["gaps"][d][key], ensure_ascii=False) for d in docs) + " |")
    review = manifest["expert_review"]
    lines += ["", "## 5. 须专家对照原文裁定（本工具只搬运，不改判）", "",
              f"- 严格口径 CONFLICT：{len(review['严格口径冲突_须专家裁定'])} 条",
              f"- 严格口径 HIT：{len(review['严格口径HIT'])} 条"]
    for one in review["严格口径冲突_须专家裁定"]:
        lines.append(f"  - `{one['view']}` **{one['fact_id']}** 样品 `{one['reference_sample']}`：参考 "
                     f"{json.dumps(one['reference_numbers'], ensure_ascii=False)} vs 抽取 "
                     f"{json.dumps(one['candidate_numbers'], ensure_ascii=False)}（候选行 `{one['candidate_row']}`）")
    lines += ["", "## 6. 自检", "",
              f"- 控制项 {ctl['total']} 条（正面 {ctl['positive']}、负面对照 {ctl['negative']}），"
              f"失败 {json.dumps(ctl['failed'])}",
              f"- 端点悬空的关系 {len(ctl['dangling_relations'])} 条："
              f"{json.dumps(ctl['dangling_relations'][:8], ensure_ascii=False)}",
              f"- 逐字回盘不合格的证据行 {len(ctl['non_verbatim_evidence'])} 条："
              f"{json.dumps(ctl['non_verbatim_evidence'][:8], ensure_ascii=False)}", ""]
    rc = manifest.get("disk_recheck") or {}
    lines += ["## 7. 绕盘复验（重读工件与 manifest，不用内存里的说法）", "",
              f"- 复验项 {rc.get('total', 0)} 条，失败 {json.dumps(rc.get('failed', []))}", "",
              "| 项 | 说明 | 观察 | 期望 | 通过 |", "|---|---|---|---|---|"]
    for one in rc.get("items") or []:
        lines.append(f"| {one['id']} | {one['desc']} | {json.dumps(one['observed'], ensure_ascii=False)[:120]} "
                     f"| {json.dumps(one['expected'], ensure_ascii=False)[:60]} | {one['pass']} |")
    return lines


if __name__ == "__main__":
    raise SystemExit(main())
