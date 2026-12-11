"""U12d: turn the U12c出口 into researcher-readable tables A–H (XLSX + CSV + JSONL).

Everything is read from `output_s026/final_knowledge/`, so the tables, the HTML and the manifest share one data
口径. Three rules come straight out of the PI rulings and are enforced here rather than stated in prose:

* only real extracted content is written; a cell whose information was never extracted stays empty, and the row says
  so instead of receiving a plausible value;
* an entity with `fields == {}` is display-linked only through a relation that actually exists in the出口 — no
  name-similarity binding;
* every row carries its knowledge-source class (本研究实验结果 / 外部文献引用 / 作者解释) separately from its
  专家知识定义 binding, because a registry match explains *what the extractor was told the term means*, not that
  the fact is true.
"""
from __future__ import annotations

import collections
import csv
import hashlib
import json
import os
import pathlib
import re
from datetime import datetime, timezone

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or pathlib.Path(__file__).resolve().parents[1])
CHAIN = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
# 文件名里的批次编号从批根目录派生：写死上一批编号会让本批交付出现自称历史批次的文件。
_m = re.fullmatch(r"output_s(\d{3})", CHAIN.name.lower())
BATCH_ID = "S" + _m.group(1) if _m else "S026"
XLSX_NAME = f"{BATCH_ID}_科研结构化数据表.xlsx"
EX = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or CHAIN / "final_knowledge")
OUT = EX / "tables"
PREP_ROOT = pathlib.Path(os.environ.get("P5_PREPROCESSED_DIR") or PILOT / "output_s026_u11e")
META_DIR = pathlib.Path(os.environ.get("P5_T02_OUT_DIR") or CHAIN / "metadata")
SUP_MAP = {"⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4", "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
           "⁻": "-", "⁺": "+", "–": "-", "—": "-", "−": "-"}
# Ordered so the longest symbol wins: `MPa` must be tried before `m`, `hours` before `h`.
ATOM = (r"° ?C|kJ ?/ ?mol|J ?/ ?mol|wt ?%|vol ?%|mol ?%|at ?%|keV|MeV|eV|MPa|kPa|GPa|mbar|bar|atm|torr|Pa"
        r"|mM|µM|uM|nm|µm|um|mm|cm|km|mg|kg|µg|ug|ng|mmol|µmol|umol|nmol|mol|mL|ml|hours|hour|hrs|hr|min"
        r"|seconds|second|sec|days|day|fold|times|Å|%|K|V|M|h|s|g|m|L")
NUM_UNIT = re.compile(
    rf"(?P<num>\d+(?:\.\d+)?)\s*[-]?\s*(?P<unit>(?:{ATOM})(?:\s*[-+]?\s*[0-9])?(?:\s*/\s*(?:{ATOM})(?:\s*[-+]?\s*[0-9])?"
    rf"|\s+(?:{ATOM})\s*-\s*[0-9])?)(?![A-Za-z0-9])")
FORMULAISH = re.compile(r"[=×]|(?<=[A-Za-z0-9])\s*/\s+(?=[A-Za-z])")


def normalize_units(text: str) -> str:
    """Map superscript exponents to ASCII one-for-one so byte offsets still address the original string."""
    return "".join(SUP_MAP.get(c, c) for c in text)


def meta_field(doc: str, field: str) -> tuple[str, str]:
    """(值, 证据 element_id) 取自 T02 元数据工件，而不是表里另抄一份。

    元数据带的是 IR 逐字文本与证据 element_id；证据若落在别的文献（附件继承主文的 DOI/标题），
    单元格里必须写明取自哪篇，否则表会把主文证据说成附件自己的证据。
    """
    path = META_DIR / f"{doc}_metadata.json"
    if not path.exists():
        return "", ""
    entry = (json.loads(path.read_text(encoding="utf-8")).get("metadata") or {}).get(field) or {}
    value = entry.get("value")
    if value in (None, ""):
        return "", ""
    ev = (entry.get("evidence") or [{}])[0]
    eid = str(ev.get("element_id") or "")
    if not eid:
        return str(value), ""
    src_doc = str(ev.get("document_id") or "")
    if src_doc and src_doc != doc:
        return str(value), f"{eid}（证据取自文献 {src_doc}，本件未自行给出该字段）"
    return str(value), eid


def _probe(path: pathlib.Path) -> dict:
    return {"path": str(path), "exists": path.exists(), "sha256": sha(path) if path.exists() else None}


def load_jsonl(path: pathlib.Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


records = load_jsonl(EX / "records.jsonl")
relations = load_jsonl(EX / "relations.jsonl")
evidence = load_jsonl(EX / "evidence.jsonl")
unresolved = load_jsonl(EX / "unresolved.jsonl")
rejected = load_jsonl(EX / "rejected_union_rows.jsonl")
gate = json.loads((EX / "chunk_gate.json").read_text(encoding="utf-8"))
coverage = json.loads((EX / "coverage_final.json").read_text(encoding="utf-8"))
manifest = json.loads((EX / "manifest.json").read_text(encoding="utf-8"))
prep = json.loads((PREP_ROOT / "preprocessing_manifest.json").read_text(encoding="utf-8"))
# 文献清单来自出口本身：新增一篇文献后表会自动多出该文献的行，不需要再改脚本里的元组。
DOCS = tuple(dict.fromkeys(str(row["document_id"]) for row in records))
if not DOCS:
    raise SystemExit(f"出口 {EX} 的 records.jsonl 没有任何文献行——先跑 export/install 再跑表。")
# 「处理过但没有行」和「没纳入范围」是两件事：范围取自出口提及过的全部文献。
SCOPE = set(DOCS)
for _row in unresolved + rejected:
    if _row.get("document_id"):
        SCOPE.add(str(_row["document_id"]))
for _row in gate:
    _head = str(_row.get("chunk") or "").split("/")
    if _head and _head[0]:
        SCOPE.add(_head[0])

by_uid = {row["row_uid"]: row for row in records}
rec_id_of_uid = {uid: row["record_id"] for uid, row in by_uid.items()}
# The出口 keys rows by row_uid; relations carry both the payload record_id and the resolved row_uid, so the
# lookups below work on either and never invent a link the出口 did not publish.
uid_by_recid: dict[str, dict[str, str]] = collections.defaultdict(dict)
for row in records:
    uid_by_recid[row["document_id"]][str(row["record_id"])] = row["row_uid"]

evidence_by_uid = collections.defaultdict(list)
for row in evidence:
    evidence_by_uid[row["row_uid"]].append(row)

doc_status = {row["document_id"]: row for row in prep.get("documents", [])}


def ir_path_of(doc: str) -> pathlib.Path:
    """IR 路径来自预处理清单声明，而不是脚本里按编号拼的文件名。"""
    rel = (doc_status.get(doc) or {}).get("document_ir")
    if rel:
        return PILOT / pathlib.PureWindowsPath(str(rel))
    return PREP_ROOT / "document_ir" / f"{doc}_document_ir.json"


ir_texts: dict[str, dict[str, str]] = collections.defaultdict(dict)
ir_pages: dict[str, dict[str, object]] = collections.defaultdict(dict)
for doc in DOCS:
    path = ir_path_of(doc)
    if not path.exists():
        continue
    body = json.loads(path.read_text(encoding="utf-8"))
    for element in body.get("elements") or []:
        ir_texts[doc][element.get("element_id")] = (element.get("text") or "").strip()
        ir_pages[doc][element.get("element_id")] = element.get("page")


def title_of(row: dict) -> str:
    return str(row.get("surface_form") or row.get("canonical_label") or row.get("record_id") or "")


def fields_of(row: dict) -> dict:
    return row.get("fields") or {}


def num_unit_pairs(text: str) -> list[tuple[str, str]]:
    """Every (value, unit) pair a string states, with the unit verbatim from the original text.

    Guards, in order: a digit glued to a preceding letter or hyphen is a formula or label (`SiO2`, `MCM-56`,
    `29Si`) and never a measurement; a string carrying `=`/`×`/` / ` is a definition or ratio, so its `%` is
    arithmetic, not a reported value.
    """
    if FORMULAISH.search(text):
        return []
    flat = normalize_units(text)
    pairs = []
    for match in NUM_UNIT.finditer(flat):
        start = match.start("num")
        before = flat[start - 1] if start else ""
        if before and (before.isalnum() or before in "-+/·(["):
            continue
        pairs.append((match.group("num"), text[match.start("unit"):match.end("unit")].strip()))
    return list(dict.fromkeys(pairs))


def value_unit(row: dict) -> tuple[str, str, str, str]:
    """Return (数值, 单位, 解析依据, 数值候选) — never silently choose between competing values."""
    fld = fields_of(row)
    if fld.get("raw_value"):
        return str(fld["raw_value"]), str(fld.get("raw_unit") or ""), "结构化字段 raw_value/raw_unit", ""
    labels = (("归一标签", str(row.get("canonical_label") or "")),
              ("原文表述", str(row.get("surface_form") or "")))
    for label, body in labels:
        if FORMULAISH.search(body):
            continue
        pairs = num_unit_pairs(body)
        if len(pairs) == 1:
            value, unit = pairs[0]
            return value, unit, f"由{label}解析（唯一带单位数值）", ""
        if len(pairs) > 1:
            return "", "", f"{label}含 {len(pairs)} 个带单位数值，出口未指定单一值", "；".join(
                f"{v} {u}".strip() for v, u in pairs)
    for label, body in labels:
        if FORMULAISH.search(body):
            continue
        plain = re.findall(r"(?<![A-Za-z0-9.\-/−–])\d+(?:\.\d+)?(?![A-Za-z0-9])", body)
        plain = list(dict.fromkeys(plain))
        if len(plain) == 1:
            return plain[0], "", f"由{label}解析（唯一数值，原文未带单位）", ""
        if len(plain) > 1:
            return "", "", f"{label}含 {len(plain)} 个无单位数值，出口未指定单一值", "；".join(plain)
    if any(FORMULAISH.search(str(row.get(k) or "")) for k in ("canonical_label", "surface_form")):
        return "", "", "原文表述为公式/定义，其中的数字不作数值解析", ""
    return "", "", "", ""



# The payload binds some entities only through field references (`PerformanceTest.sample_ref`,
# `CharacterizationFeature.feature_value_refs`, …). Those are the extractor's own statements, so resolving them is a
# legal display link; a reference whose target is absent from the出口 stays visible as unresolved text instead of
# being dropped or matched by name similarity.
_key_names = {k for r in records for k in fields_of(r)}
REF_KEYS = tuple(sorted({k for k in _key_names if k.endswith("_ref") or k.endswith("_refs")} |
                        {"coordinate_quantities", "parameter_refs"} - {"feature_id"}))
ref_forward: dict[str, list[tuple[str, str | None, str]]] = collections.defaultdict(list)
ref_reverse: dict[str, list[tuple[str, dict]]] = collections.defaultdict(list)
ref_census = collections.Counter()
for row in records:
    for key in REF_KEYS:
        raw = fields_of(row).get(key)
        for item in (raw if isinstance(raw, list) else [raw]):
            if item in (None, "", {}, []):
                continue
            if isinstance(item, dict):
                ref_forward[row["row_uid"]].append(
                    (key, None, "词条:" + str(item.get("term_id") or item.get("registry_id") or "")))
                ref_census[f"{key}:registry"] += 1
                continue
            text = str(item)
            target = uid_by_recid[row["document_id"]].get(text)
            ref_forward[row["row_uid"]].append((key, target, text))
            ref_census[f"{key}:{'命中出口记录' if target else '未落到出口记录'}"] += 1
            if target:
                ref_reverse[target].append((key, row))


def ref_links(row: dict, want: str = "both") -> list[tuple[str, str, dict]]:
    """Field-reference neighbours of a record as (key, direction, row) — direction out/in."""
    out = []
    if want in ("both", "out"):
        for key, target, _raw in ref_forward.get(row["row_uid"], []):
            if target:
                out.append((key, "out", by_uid[target]))
    if want in ("both", "in"):
        for key, source in ref_reverse.get(row["row_uid"], []):
            out.append((key, "in", source))
    return out


def unresolved_refs(row: dict) -> list[str]:
    return [f"{key}→{raw}（出口无此记录）" for key, target, raw in ref_forward.get(row["row_uid"], [])
            if target is None and not raw.startswith("词条:")]


def registry_refs(row: dict) -> list[str]:
    return [f"{key}={raw}" for key, _t, raw in ref_forward.get(row["row_uid"], [])
            if raw.startswith("词条:")]


def binding_note(row: dict) -> str:
    """How this row's associations were obtained — relation edge, field reference, or neither."""
    parts = []
    predicates = sorted({str(rel.get("predicate")) for rel in incident(row)})
    if predicates:
        parts.append("关系边:" + "/".join(predicates))
    keys = sorted({key for key, _d, _r in ref_links(row)})
    if keys:
        parts.append("字段引用:" + "/".join(keys))
    loose = unresolved_refs(row)
    if loose:
        parts.append("未落记录引用:" + "; ".join(loose))
    return "；".join(parts) or "无关系边、无字段引用"


def statement_class(row: dict) -> str:
    origin, rtype = row.get("origin"), row.get("record_type")
    if origin == "EXTERNAL_REFERENCE":
        return "外部文献引用"
    if rtype == "Claim":
        return "作者解释（文内推断）"
    if origin == "DIRECT_OBSERVATION":
        return "本研究实验结果（直接观测）"
    return "本研究实验结果（作者陈述）"


def expert_binding(row: dict) -> str:
    ref, status = row.get("vocabulary_ref"), row.get("mapping_status")
    if not ref:
        return ""
    return f"{ref}（{status}）" if status else str(ref)


def evidence_cells(row: dict) -> tuple[str, str, str]:
    """Return (element_ids, page/locator, quoted source text) exactly as the出口 published them."""
    rows = evidence_by_uid.get(row["row_uid"], [])
    elements, places, quotes = [], [], []
    for item in rows:
        element = item.get("element_id")
        if element not in elements:
            elements.append(element)
        page = item.get("page") or ir_pages.get(row["document_id"], {}).get(element)
        place = f"p.{page}" if page else ""
        locator = str(item.get("locator") or "")
        cell = f"{place} {locator}".strip()
        if cell and cell not in places:
            places.append(cell)
        anchor = next((a for a in (row.get("anchors") or []) if a.get("element_id") == element), {})
        quote = anchor.get("quote") or ""
        excerpt = str(item.get("element_text_excerpt") or "")
        text = quote or excerpt
        if text and text[:180] not in " ".join(quotes):
            quotes.append(text[:180])
    return ("; ".join(str(e) for e in elements), "; ".join(places),
            " ‖ ".join(quotes) if quotes else "出口未记录原文引文（仅有 element_id 锚点）")


def doc_relations(doc: str) -> list[dict]:
    return [row for row in relations if row["document_id"] == doc]


def incident(row: dict) -> list[dict]:
    """Relations in the出口 that touch this record — the only legal way to bind an attribute-less entity."""
    doc, rid = row["document_id"], str(row.get("record_id"))
    out = []
    for rel in doc_relations(doc):
        if rel.get("subject_row_uid") == row["row_uid"] or rel.get("object_row_uid") == row["row_uid"]:
            out.append(rel)
            continue
        if (rel.get("subject_ref") == rid or rel.get("object_ref") == rid) and (
                uid_by_recid[doc].get(rel.get("subject_ref")) == row["row_uid"]
                or uid_by_recid[doc].get(rel.get("object_ref")) == row["row_uid"]):
            out.append(rel)
    return out


def other(rel: dict, row: dict) -> dict | None:
    here = str(row.get("record_id"))
    if rel.get("subject_row_uid") == row["row_uid"] or rel.get("subject_ref") == here:
        return by_uid.get(rel.get("object_row_uid"))
    return by_uid.get(rel.get("subject_row_uid"))


VALUE_TYPES = ("QuantityRecord", "Measurement", "Observation", "PropertyObservation")


def linked_values(row: dict) -> list[tuple[dict, str]]:
    """Quantity/observation rows the出口 attaches to this entity, tagged with the route that attached them."""
    out, seen = [], set()
    for rel in incident(row):
        if rel.get("predicate") != "HAS_VALUE":
            continue
        target = other(rel, row)
        if target and target.get("record_type") in VALUE_TYPES:
            out.append((target, f"关系边:{rel.get('predicate')}"))
            seen.add(target["row_uid"])
    for key, direction, target in ref_links(row):
        if target.get("record_type") in VALUE_TYPES and target["row_uid"] not in seen:
            out.append((target, f"字段引用:{key}({direction})"))
            seen.add(target["row_uid"])
    return out


def value_text(row: dict) -> str:
    value, unit, basis, candidates = value_unit(row)
    if value:
        return f"{value} {unit}".strip()
    if candidates:
        return f"候选 {candidates}（{basis}）"
    return ""


def term_text(raw) -> str:
    """A registry descriptor renders as its term id; free text stays verbatim."""
    if isinstance(raw, dict):
        return str(raw.get("term_id") or raw.get("registry_id") or "")
    if isinstance(raw, list):
        return "、".join(term_text(x) for x in raw if x)
    return str(raw or "")


def technique_of(row: dict) -> str:
    return term_text(fields_of(row).get("technique_ref")) or title_of(row)


def ref_cell(row: dict, key: str) -> str:
    """Resolve one reference field the way the payload states it: record title, or the text with a note."""
    parts = []
    for k, target, raw in ref_forward.get(row["row_uid"], []):
        if k != key or raw.startswith("词条:"):
            continue
        if target:
            row2 = by_uid[target]
            parts.append(f"{title_of(row2)}[{row2['record_id']}]")
        else:
            parts.append(f"{raw}（出口无对应记录）")
    return "、".join(dict.fromkeys(parts))



def find_invented(rows: list[dict]) -> list[dict]:
    """Flag a published value that no source text of its own row contains."""
    hits = []
    for row in rows:
        corpus = normalize_units(" ".join(str(row.get(k) or "") for k in ("数值原文", "归一标签")))
        if row.get("数值") and str(row["数值"]) not in corpus:
            hits.append({"记录ID": row.get("记录ID"), "数值": row["数值"], "原因": "数值不在该行原文/归一标签中"})
        if row.get("单位") and normalize_units(str(row["单位"])) not in corpus:
            hits.append({"记录ID": row.get("记录ID"), "单位": row["单位"], "原因": "单位不在该行原文/归一标签中"})
    return hits


def base_cols(row: dict) -> dict:
    elements, places, quotes = evidence_cells(row)
    return {"记录ID": row.get("record_id"), "记录类型": row.get("record_type"),
            "原文表述": row.get("surface_form") or "", "归一标签": row.get("canonical_label") or "",
            "知识来源类别": statement_class(row), "信息状态": row.get("information_status"),
            "专家知识定义绑定": expert_binding(row), "映射状态": row.get("mapping_status"),
            "关联方式": binding_note(row),
            "数据出处(layer)": "+".join(row.get("lineage") or []),
            "分块": f"{row.get('profile_id')}/{row.get('chunk_id')}",
            "证据element_id": elements, "证据位置": places, "原文证据": quotes}


def relation_summary(row: dict) -> str:
    parts = []
    for rel in incident(row):
        subject = by_uid.get(rel.get("subject_row_uid")) or {}
        obj = by_uid.get(rel.get("object_row_uid")) or {}
        parts.append(f"{title_of(subject) or rel.get('subject_ref')} —{rel.get('predicate')}→ "
                     f"{title_of(obj) or rel.get('object_ref') or obj.get('record_type') or '未落对象'}")
    return " ; ".join(dict.fromkeys(parts))


tables: dict[str, tuple[str, list[dict]]] = {}

# ------------------------------------------------------------------ A 文献基本信息
rows_a = []
for doc in sorted(doc_status):
    info = doc_status[doc]
    in_scope = doc in SCOPE
    doc_records = [r for r in records if r["document_id"] == doc]
    doc_relations_rows = [r for r in relations if r["document_id"] == doc]
    title, title_eid = meta_field(doc, "title")
    doi, doi_eid = meta_field(doc, "doi")
    supports = sorted({title_of(r) for r in doc_records if r["record_type"] in ("Support", "Catalyst",
                                                                                "CatalystSample")})[:6]
    metrics = sorted({str(fields_of(r).get("property_ref") or title_of(r))
                      for r in doc_records if r["record_type"] in ("PerformanceTest", "PropertyObservation")})[:6]
    if in_scope:
        processed = len({(r["profile_id"], r["chunk_id"]) for r in doc_records})
        state = "已处理" if processed else "处理失败"
    else:
        state = "本轮未纳入抽取范围"
    rows_a.append({"文献编号": doc, "标题": title or "（本轮未抽取，不提供标题）",
                   "标题证据element_id": title_eid, "DOI": doi or "（本轮未抽取，不提供DOI）",
                   "DOI证据element_id": doi_eid,
                   "归属": ("正文" if info.get("role", "").startswith("main") else "Supporting Information"),
                   "父文献": info.get("parent_document_id") or "—",
                   "源文件": pathlib.PureWindowsPath(str(info.get("path"))).name,
                   "IR源文件校验和一致": "是" if info.get("status") == "PASS" else "否",
                   "研究对象（由本轮已抽取实体归纳）": ("、".join(supports) if supports else "—"),
                   "涉及性能指标": ("、".join(str(m) for m in metrics) if metrics else "—"),
                   "本轮处理状态": state,
                   "有效Records": len(doc_records), "有效Relations": len(doc_relations_rows),
                   "证据行": sum(1 for r in evidence if r["document_id"] == doc),
                   "知识缺口行": sum(1 for r in unresolved if r["document_id"] == doc),
                   "备注": ("附件材料：证据仅覆盖该附件正文，不能代表完整论文"
                            if info.get("role") == "supplementary_material" else "")})
rows_a.sort(key=lambda r: (r["本轮处理状态"] == "本轮未纳入抽取范围", r["文献编号"]))
tables["A"] = ("A_文献基本信息", rows_a)

# ------------------------------------------------------------------ B 催化剂组成
rows_b = []
for doc in DOCS:
    samples = [r for r in records if r["document_id"] == doc
               and r["record_type"] in ("CatalystSample", "Catalyst")]
    for row in samples:
        components, supports, promoters, loadings, others = [], [], [], [], []
        for rel in incident(row):
            target = other(rel, row)
            if not target:
                continue
            predicate = rel.get("predicate")
            if predicate == "SUPPORTED_ON":
                supports.append(title_of(target))
            elif predicate == "MODIFIED_BY":
                promoters.append(title_of(target))
            elif predicate in ("HAS_COMPONENT", "HAS_VALUE", "HAS_FEATURE", "ABOUT_SAMPLE", "MEASURES",
                               "CORRELATES_WITH"):
                (components if predicate == "HAS_COMPONENT" else others).append(title_of(target))
        for target, route in linked_values(row):
            value, unit, _basis, candidates = value_unit(target)
            text = f"{value} {unit}".strip() if value else (f"候选 {candidates}" if candidates else "")
            if text and (unit.lower().startswith(("wt", "mol", "at")) or "%" in unit or "%" in candidates):
                loadings.append(f"{title_of(target)}｜{text}（{route}）")
        rows_b.append({"文献编号": doc, "样品编号/名称": title_of(row),
                       "活性组分": "、".join(dict.fromkeys(components)) or "未通过关系给出",
                       "载体": "、".join(dict.fromkeys(supports)) or "未通过关系给出",
                       "助剂/改性": "、".join(dict.fromkeys(promoters)),
                       "组成/化学式（原文）": row.get("canonical_label") or "",
                       "角色": row["record_type"],
                       "负载量": "；".join(dict.fromkeys(loadings)),
                       "其他关联实体": "、".join(dict.fromkeys(others)),
                       "关系数": len(incident(row)), **base_cols(row)})
    # Every component/support/promoter record keeps its own row so its evidence stays addressable; the sample column
    # names the linked sample only when a relation edge or a field reference says so.
    for row in records:
        if row["document_id"] != doc or row["record_type"] not in ("CatalystComponent", "Support", "Promoter"):
            continue
        edges = incident(row)
        owners = [other(e, row) for e in edges
                  if other(e, row) and other(e, row)["record_type"] in ("CatalystSample", "Catalyst")]
        owners += [t for _k, _d, t in ref_links(row) if t["record_type"] in ("CatalystSample", "Catalyst")]
        partners = [t for t in ([other(e, row) for e in edges] + [t for _k, _d, t in ref_links(row)]) if t]
        rows_b.append({"文献编号": doc,
                       "样品编号/名称": "、".join(title_of(o) for o in owners) or "（出口未关联样品）",
                       "活性组分": title_of(row) if row["record_type"] == "CatalystComponent" else "",
                       "载体": title_of(row) if row["record_type"] == "Support" else "",
                       "助剂/改性": title_of(row) if row["record_type"] == "Promoter" else "",
                       "角色": row["record_type"],
                       "组成/化学式（原文）": row.get("canonical_label") or "",
                       "负载量": "；".join(dict.fromkeys(
                           value_text(t) for t in partners if value_text(t)
                           and (value_unit(t)[1].lower().startswith(("wt", "mol", "at")) or "%" in value_unit(t)[1]
                                or "%" in value_unit(t)[3]))),
                       "其他关联实体": "、".join(dict.fromkeys(title_of(t) for t in partners if t not in owners)) or
                       "无明确关系，未擅自绑定",
                       "关系数": len(edges), **base_cols(row)})
tables["B"] = ("B_催化剂组成", rows_b)

# ------------------------------------------------------------------ C 催化剂制备
rows_c = []
for doc in DOCS:
    for row in [r for r in records if r["document_id"] == doc and r["record_type"] == "PreparationProcess"]:
        products = [other(rel, row) for rel in incident(row) if rel.get("predicate") == "PREPARED_BY"]
        products = [p for p in products if p]
        precursors = [other(rel, row) for rel in incident(row)
                      if rel.get("predicate") in ("HAS_COMPONENT", "PREPARED_BY") and other(rel, row)
                      and other(rel, row)["record_type"] in ("CatalystComponent", "Support", "Promoter")]
        values = []
        for target, route in linked_values(row):
            text = value_text(target)
            if text:
                values.append(f"{title_of(target)}: {text}（{route}）")
        fld = fields_of(row)
        steps = fld.get("ordered_steps") or []
        rows_c.append({"文献编号": doc,
                       "所得样品": "、".join(title_of(p) for p in products)
                       or ref_cell(row, "sample_ref") or "未通过关系给出",
                       "制备方法": title_of(row), "方法引用(technique_ref)": technique_of(row),
                       "步骤": " → ".join(str(s) for s in steps) if isinstance(steps, list) else str(steps),
                       "前驱体/原料": "、".join(title_of(p) for p in precursors),
                       "参数引用(parameter_refs)": ref_cell(row, "parameter_refs"),
                       "温度": fld.get("temperature") or "", "时间/时长": term_text(fld.get("duration")),
                       "气氛": fld.get("atmosphere") or "",
                       "关联数值": "；".join(dict.fromkeys(values)),
                       "关系数": len(incident(row)), **base_cols(row)})
tables["C"] = ("C_催化剂制备", rows_c)

# ------------------------------------------------------------------ D 表征分析
rows_d = []
for doc in DOCS:
    procs = [r for r in records if r["document_id"] == doc and r["record_type"] == "CharacterizationProcess"]
    features_by_uid = collections.defaultdict(list)
    for feature in [r for r in records if r["document_id"] == doc
                    and r["record_type"] == "CharacterizationFeature"]:
        for rel in incident(feature):
            if rel.get("predicate") == "HAS_FEATURE":
                owner = other(rel, feature)
                if owner:
                    features_by_uid[owner["row_uid"]].append(feature)
    claims = [r for r in records if r["document_id"] == doc and r["record_type"] == "Claim"]
    for row in procs:
        feats = features_by_uid.get(row["row_uid"], [])
        samples = [other(rel, row) for rel in incident(row)
                   if rel.get("predicate") in ("ABOUT_SAMPLE",) and other(rel, row)]
        values = [f"{title_of(row)}: {value_text(row)}（关系边/自身）"] if value_text(row) else []
        for target, route in linked_values(row):
            text = value_text(target)
            if text:
                values.append(f"{title_of(target)}: {text}（{route}）")
        for feature in feats:
            for target, route in linked_values(feature):
                text = value_text(target)
                if text:
                    values.append(f"{title_of(feature)}→{title_of(target)}: {text}（{route}）")
            text = value_text(feature)
            if text:
                values.append(f"{title_of(feature)}: {text}（HAS_FEATURE 端点自身）")
        conditions = sorted({title_of(c) for rel in incident(row) for c in [other(rel, row)] if c
                             and c["record_type"] == "ConditionSet"})
        fld = fields_of(row)
        technique = technique_of(row)
        # 作者解释: claims that cite the same evidence element as this characterization record.
        my_elements = {e["element_id"] for e in evidence_by_uid.get(row["row_uid"], [])}
        linked_claims = [c for c in claims
                         if my_elements & {e["element_id"] for e in evidence_by_uid.get(c["row_uid"], [])}]
        rows_d.append({"文献编号": doc, "样品": "、".join(title_of(s) for s in samples)
                       or ref_cell(row, "sample_ref") or "未通过关系给出",
                       "所属表征过程": title_of(row), "行角色": "表征过程",
                       "表征技术": technique, "仪器/参数": term_text(fld.get("instrument")),
                       "预处理": term_text(fld.get("pretreatment")),
                       "测量指标": "、".join(term_text(t) for t in (fld.get("measured_registry_terms") or [])),
                       "特征/峰": "、".join(title_of(f) for f in feats),
                       "数值+单位": "；".join(dict.fromkeys(values)) or "本轮未抽得数值",
                       "条件": "、".join(conditions) or ref_cell(row, "conditions_ref"),
                       "词条引用(registry)": "；".join(registry_refs(row)),
                       **base_cols(row),
                       "同证据原文的作者解释": " ‖ ".join(title_of(c)[:150] for c in linked_claims[:3])})
    for feature in [r for r in records if r["document_id"] == doc
                    and r["record_type"] == "CharacterizationFeature"]:
        parents = [other(rel, feature) for rel in incident(feature)
                   if rel.get("predicate") == "HAS_FEATURE" and other(rel, feature)]
        rows_d.append({"文献编号": doc,
                       "样品": "、".join(title_of(s) for rel in incident(feature)
                                     for s in [other(rel, feature)]
                                     if s and s["record_type"] in ("CatalystSample", "Catalyst"))
                       or ref_cell(feature, "sample_ref") or "未通过关系给出",
                       "所属表征过程": "、".join(title_of(p) for p in parents) or "（出口未关联表征过程）",
                       "行角色": "表征特征",
                       "表征技术": technique_of(feature), "仪器/参数": "", "预处理": "",
                       "测量指标": term_text(fields_of(feature).get("feature_kind")),
                       "特征/峰": title_of(feature),
                       "数值+单位": "；".join(
                           dict.fromkeys([x for x in [value_text(feature)] + [
                               f"{title_of(t)}: {value_text(t)}（{r}）"
                               for t, r in linked_values(feature) if value_text(t)] if x])) or "本轮未抽得数值",
                       "条件": ref_cell(feature, "conditions_ref"),
                       "词条引用(registry)": "；".join(registry_refs(feature)),
                       **base_cols(feature), "同证据原文的作者解释": ""})
tables["D"] = ("D_表征分析", rows_d)

# ------------------------------------------------------------------ E 反应条件
rows_e = []
for doc in DOCS:
    for row in [r for r in records if r["document_id"] == doc and r["record_type"] == "ConditionSet"]:
        linked = [f"关系边:{rel.get('predicate')}→{title_of(other(rel, row))}"
                  for rel in incident(row) if other(rel, row)]
        linked += [f"字段引用:{key}←{title_of(src)}" for key, direction, src in ref_links(row)
                   if direction == "in"]
        fld = fields_of(row)
        rows_e.append({"文献编号": doc, "条件记录": title_of(row),
                       "反应体系/上下文": term_text(fld.get("raw_condition_text")),
                       "温度": term_text(fld.get("temperature")), "压力": term_text(fld.get("pressure")),
                       "进料组成": term_text(fld.get("feed_composition")),
                       "浓度": term_text(fld.get("concentration")),
                       "溶剂": term_text(fld.get("solvent")), "气氛": term_text(fld.get("atmosphere")),
                       "时间/接触": term_text(fld.get("flow_or_contact_time")),
                       "其他已报告条件": term_text(fld.get("other_conditions")),
                       "出口中的关联对象": "；".join(dict.fromkeys(linked)) or "无明确关系，未擅自绑定",
                       "关系数": len(incident(row)), **base_cols(row)})
tables["E"] = ("E_反应条件", rows_e)

# ------------------------------------------------------------------ F 催化性能
rows_f = []
PERF_TYPES = ("PerformanceTest", "PropertyObservation", "QuantityRecord", "Measurement", "Observation")
for doc in DOCS:
    for row in [r for r in records if r["document_id"] == doc and r["record_type"] in PERF_TYPES]:
        value, unit, basis_note, candidates = value_unit(row)
        conditions, samples, tests = [], [], []
        for rel in incident(row):
            target = other(rel, row)
            if not target:
                continue
            if target["record_type"] == "ConditionSet":
                conditions.append(f"{title_of(target)}（关系边:{rel.get('predicate')}）")
            elif target["record_type"] in ("CatalystSample", "Catalyst", "PerformanceTest"):
                (tests if target["record_type"] == "PerformanceTest" else samples).append(
                    f"{title_of(target)}（关系边:{rel.get('predicate')}）")
        for key, direction, target in ref_links(row):
            label = f"{title_of(target)}（字段引用:{key}/{direction}）"
            if target["record_type"] == "ConditionSet":
                conditions.append(label)
            elif target["record_type"] in ("CatalystSample", "Catalyst"):
                samples.append(label)
            elif target["record_type"] == "PerformanceTest":
                tests.append(label)
        for key in ("sample_ref", "condition_ref"):
            for k, target, raw in ref_forward.get(row["row_uid"], []):
                if k == key and target is None and not raw.startswith("词条:"):
                    (samples if key == "sample_ref" else conditions).append(f"{raw}（字段引用未落到出口记录）")
        fld = fields_of(row)
        basis = fld.get("basis") or fld.get("data_origin") or ""
        rows_f.append({"文献编号": doc,
                       "样品": "；".join(dict.fromkeys(samples)) or "未通过关系给出",
                       "实验条件": "；".join(dict.fromkeys(conditions)) or "未通过关系给出",
                       "性能指标/对象": title_of(row),
                       "归一属性": term_text(fld.get("property_ref")) or row.get("canonical_label") or "",
                       "数值": value, "单位": unit, "解析依据": basis_note, "数值候选": candidates,
                       "数值原文": row.get("surface_form") or "",
                       "比较基准/basis": str(basis),
                       "所属测试": "；".join(dict.fromkeys(tests)),
                       "关系数": len(incident(row)), **base_cols(row)})
tables["F"] = ("F_催化性能", rows_f)

# ------------------------------------------------------------------ G 科学关系与机理
rows_g = []
for rel in relations:
    subject = by_uid.get(rel.get("subject_row_uid")) or {}
    obj = by_uid.get(rel.get("object_row_uid")) or {}
    elements, places, quotes = evidence_cells(rel)
    claim_text = ""
    my_elements = {e["element_id"] for e in evidence_by_uid.get(rel["row_uid"], [])}
    same_evidence_claims = [c for c in records if c["record_type"] == "Claim" and c["document_id"] == rel["document_id"]
                            and my_elements & {e["element_id"] for e in evidence_by_uid.get(c["row_uid"], [])}]
    if same_evidence_claims:
        claim_text = " ‖ ".join(title_of(c)[:150] for c in same_evidence_claims[:2])
    rows_g.append({"文献编号": rel["document_id"], "主体": title_of(subject) or rel.get("subject_ref"),
                   "主体类型": subject.get("record_type") or "", "关系": rel.get("predicate"),
                   "客体": title_of(obj) or rel.get("object_ref") or rel.get("object_type") or "",
                   "客体类型": obj.get("record_type") or rel.get("object_type") or "",
                   "客体是否落在出口记录": "是" if obj else "否（外部/未落对象）",
                   "限定词": json.dumps(rel.get("qualifiers") or {}, ensure_ascii=False),
                   "映射状态": rel.get("mapping_status"),
                   "知识来源类别": ("外部文献引用" if rel.get("origin") == "EXTERNAL_REFERENCE"
                                    else "作者解释（同证据原文）" if claim_text
                                    else "本研究实验结果（关系陈述）"),
                   "同证据原文的作者解释": claim_text,
                   "数据出处(layer)": "+".join(rel.get("lineage") or []),
                   "分块": f"{rel.get('profile_id')}/{rel.get('chunk_id')}",
                   "关系ID": rel.get("relation_id"),
                   "证据element_id": elements, "证据位置": places, "原文证据": quotes})
tables["G"] = ("G_科学关系与机理", rows_g)

# ------------------------------------------------------------------ H 知识缺口
rows_h = []
for entry in unresolved:
    row = entry["row"] or {}
    task_id = row.get("task_id") or ""
    rows_h.append({"文献编号": entry["document_id"], "缺口类型": "抽取阶段显式未解决",
                   "原因码": row.get("reason"), "关联任务": task_id,
                   "说明": str(row.get("details") or row.get("detail") or row.get("note") or "")[:400],
                   "原文/语义保留": str(row.get("sentence") or row.get("evidence") or row.get("quote") or "")[:300],
                   "分块": f"{entry.get('profile_id')}/{entry.get('chunk_id')}",
                   "严格闸门": entry.get("strict_gate")})
state_names = {"SENT_BUT_NOT_ADDRESSED": "已规划并送入请求，但响应未处理",
               "NOT_SENT_TO_REQUEST": "本轮未进入请求（未派发）",
               "SENT_BUT_CHUNK_OUTPUT_EMPTY": "已送入请求但该分块响应为空",
               "EXPLICIT_UNRESOLVED_WITH_REASON": "显式未解决并给出原因",
               "COVERED_IN_CHUNK_EVIDENCE": "已由本块证据覆盖",
               "COVERED_BY_OFF_CHUNK_EVIDENCE": "由块外证据覆盖"}
for chunk in coverage["chunks"]:
    for task in chunk.get("tasks") or []:
        if task.get("state") in ("COVERED_IN_CHUNK_EVIDENCE", "COVERED_BY_OFF_CHUNK_EVIDENCE"):
            continue
        rows_h.append({"文献编号": chunk.get("document_id"), "缺口类型": "覆盖检查缺口",
                       "原因码": task.get("state"), "关联任务": task.get("task_id"),
                       "说明": f"{state_names.get(task.get('state'), task.get('state'))}；谓词 "
                               f"{task.get('predicate')}；{str(task.get('detail') or '')[:200]}",
                       "原文/语义保留": str(task.get("reason_detail") or task.get("note") or "")[:300],
                       "分块": f"{chunk.get('profile_id')}/{chunk.get('chunk_id')}",
                       "严格闸门": "PASS"})
for entry in rejected:
    row = entry.get("row") or {}
    rows_h.append({"文献编号": entry["document_id"], "缺口类型": "未进入严格出口的行",
                   "原因码": entry.get("reason"), "关联任务": str(row.get("task_id") or ""),
                   "说明": f"{entry.get('gate_step')}；"
                           f"{'; '.join(str(e) for e in (entry.get('union_validator_errors') or []))[:200]}",
                   "原文/语义保留": str(row.get("surface_form") or row.get("predicate") or "")[:300],
                   "分块": f"{entry.get('profile_id')}/{entry.get('chunk_id')}", "严格闸门": "非严格"})
tables["H"] = ("H_知识缺口", rows_h)

# ------------------------------------------------------------------ I 作者解释与证据陈述
rows_i = []
for row in records:
    if row["record_type"] not in ("Claim", "Evidence"):
        continue
    edges = [f"{rel.get('predicate')}→{title_of(other(rel, row)) or other(rel, row).get('record_type')}"
             for rel in incident(row) if other(rel, row)]
    rows_i.append({"文献编号": row["document_id"],
                   "陈述类型": "作者解释/论断" if row["record_type"] == "Claim" else "文内证据陈述",
                   "陈述原文": row.get("surface_form") or "",
                   "归一表述": row.get("canonical_label") or "",
                   "关联实体": "；".join(dict.fromkeys(
                       edges + [f"字段引用:{k}→{title_of(t)}" for k, _d, t in ref_links(row)]))
                   or "无明确关系，未擅自绑定",
                   "关系数": len(incident(row)), **base_cols(row)})
tables["I"] = ("I_作者解释与证据陈述", rows_i)

# ------------------------------------------------------------------ J 谱峰信号与归属
# 交付批出口里没有 PeakSignal 记录，本批 SS-NMR 通道有——没有这张表，出口的峰信号就进不了任何表。
rows_j = []
for row in records:
    if row["record_type"] != "PeakSignal":
        continue
    fld = fields_of(row)
    procs = [other(rel, row) for rel in incident(row)
             if other(rel, row) and other(rel, row)["record_type"] == "CharacterizationProcess"]
    landing = sorted({by_uid[t]["record_type"] for k, t, raw in ref_forward.get(row["row_uid"], [])
                      if k == "sample_ref" and t and raw and not raw.startswith("词条:")})
    shift = term_text(fld.get("chemical_shift"))
    rows_j.append({"文献编号": row["document_id"],
                   "核种": term_text(fld.get("nucleus")),
                   "峰标签": term_text(fld.get("peak_label")) or title_of(row),
                   "化学位移": shift or "本轮未抽得数值（出口该记录 chemical_shift 字段为空）",
                   "峰归属": term_text(fld.get("assignment")),
                   "归属依据": term_text(fld.get("assignment_basis")),
                   "积分/耦合": term_text(fld.get("integration_or_coupling")),
                   "关联样品(sample_ref)": ref_cell(row, "sample_ref") or "未通过关系给出",
                   "sample_ref落点记录类型": "、".join(landing) or "无落点记录",
                   "所属表征过程": "、".join(title_of(p) for p in procs) or "（出口未关联表征过程）",
                   **base_cols(row)})
tables["J"] = ("J_谱峰信号与归属", rows_j)

# ------------------------------------------------------------------ write CSV + XLSX + JSONL
OUT.mkdir(parents=True, exist_ok=True)
written = {}
for letter, (name, rows) in sorted(tables.items()):
    columns = list(rows[0]) if rows else ["（本轮无该类记录）"]
    with (OUT / f"{name}.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    with (OUT / f"{name}.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    written[letter] = {"name": name, "rows": len(rows), "columns": len(columns),
                       "csv_sha256": sha(OUT / f"{name}.csv")}

import openpyxl  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402
from openpyxl.utils import get_column_letter  # noqa: E402

book = openpyxl.Workbook()
book.remove(book.active)
for letter, (name, rows) in sorted(tables.items()):
    sheet = book.create_sheet(letter[:1])
    columns = list(rows[0]) if rows else ["说明"]
    sheet.append(columns)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2F5597")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row in rows:
        sheet.append([row.get(c) if not isinstance(row.get(c), (dict, list))
                      else json.dumps(row.get(c), ensure_ascii=False) for c in columns])
    widths = []
    for index, column in enumerate(columns, start=1):
        longest = max([len(str(column))] + [len(str(row.get(column) or "")) for row in rows[:200]])
        widths.append(min(max(12, longest + 2), 62))
        sheet.column_dimensions[get_column_letter(index)].width = widths[-1]
    for line in sheet.iter_rows(min_row=2):
        for cell in line:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
book.save(OUT / XLSX_NAME)

# ------------------------------------------------------------------ verification + manifest
recount = {letter: sum(1 for _ in (OUT / f"{name}.jsonl").open(encoding="utf-8"))
           for letter, (name, _) in tables.items()}
record_uids = {row["row_uid"] for row in records}
rows_bf = [(letter, row) for letter in ("B", "C", "D", "E", "F", "I", "J") for row in tables[letter][1]]
shown_ids = {(row.get("文献编号"), str(row.get("记录ID"))) for _, row in rows_bf if row.get("记录ID")}
missing_records = [f"{r['document_id']}/{r['record_id']}({r['record_type']})" for r in records
                   if (r["document_id"], str(r["record_id"])) not in shown_ids]
missing_relations = [f"{rel['document_id']}/{rel['relation_id']}" for rel in relations
                     if str(rel["relation_id"]) not in {str(g["关系ID"]) for g in tables["G"][1]}]
bad_ref = [row for _, row in rows_bf if row.get("记录ID") and row["记录ID"] not in
           {r["record_id"] for r in records}]
empty_source = sum(1 for _, row in rows_bf if not row.get("证据element_id"))
unbound = sum(1 for _, row in rows_bf if "无明确关系，未擅自绑定" in " ".join(str(v) for v in row.values()))
invented = find_invented(tables["F"][1])


# 化学位移只能来自该行记录自身的 chemical_shift 字段：把归一标签里的配位编号（B[4]）读成位移值，
# 就是凭空造一个物质量，必须在闸门里报红而不是靠生成端自觉。
shift_raw = {(r["document_id"], str(r["record_id"])): json.dumps(fields_of(r).get("chemical_shift"),
                                                                  ensure_ascii=False)
             for r in records if r["record_type"] == "PeakSignal"}


def find_invented_shift(rows: list[dict]) -> list[str]:
    """Flag a J-row shift value that the record's own chemical_shift field does not contain."""
    return [f"{r['记录ID']}:{r['化学位移']}" for r in rows
            if not str(r["化学位移"]).startswith("本轮未抽得数值")
            and str(r["化学位移"]) not in shift_raw.get((r["文献编号"], str(r["记录ID"])), "\u0000")]


j_bad_shift = find_invented_shift(tables["J"][1])
self_test_j = ({"真实行不误报": j_bad_shift == [],
                "把标签数字当位移会被抓": bool(find_invented_shift(
                    [dict(tables["J"][1][0], 化学位移="4")]))}
               if tables["J"][1] else
               {"真实行不误报": True, "把标签数字当位移会被抓": "NO_PEAK_SIGNAL_ROWS_IN_BATCH"})
_j_unobservable = [k for k, v in self_test_j.items() if v is not True]

bind_route = collections.Counter()
for _letter, row in rows_bf:
    note = str(row.get("关联方式") or "")
    if note.startswith("关系边"):
        bind_route["关系边"] += 1
    elif note.startswith("字段引用"):
        bind_route["仅字段引用"] += 1
    elif note.startswith("未落记录引用"):
        bind_route["仅未落记录引用"] += 1
    else:
        bind_route["无关联"] += 1
xlsx = OUT / XLSX_NAME
real_row = next((r for r in tables["F"][1] if r["数值"]), tables["F"][0])
self_test = {"真实行不误报": find_invented([real_row]) == [],
             "注入假数值被抓": bool(find_invented([dict(real_row, 数值="98765")]))}

tables_manifest = {
    "unit": f"P5-S{BATCH_ID[1:3]}.{BATCH_ID[3]}-U12d 科研结构化数据表",
    "created_at": datetime.now(timezone.utc).isoformat(),
    "single_source_of_truth": str(EX),
    "documents_derived_from_exit": list(DOCS),
    "upstream_inputs": {
        "preprocessing_manifest": _probe(PREP_ROOT / "preprocessing_manifest.json"),
        "document_ir": {doc: _probe(ir_path_of(doc)) for doc in DOCS},
        "metadata_artifacts": {doc: _probe(META_DIR / f"{doc}_metadata.json") for doc in DOCS},
    },
    "source_sha256": {name: sha(EX / name) for name in
                     ("records.jsonl", "relations.jsonl", "evidence.jsonl", "unresolved.jsonl",
                      "rejected_union_rows.jsonl", "chunk_gate.json", "coverage_final.json", "manifest.json")},
    "reference_facts_used_for_columns": "无：A–H 表只写本轮已抽取内容；U12a 独立参考事实集仅用于 U12b 评价，"
                                        "不作为表格数值来源",
    "known_empty_columns": {
        "B.负载量": "出口里的负载量语句（如 FU003 “Ni loadings of approximately 10 wt %”、“Pd loading of approximately "
                    "0.2 wt %”）都是独立 QuantityRecord 行，既无 HAS_VALUE 关系边也无 *_ref 字段引用指向样品，"
                    "因此不填入 B 表；数值本身在 F 表逐行给出，缺口原因见 H 表 RELATION_ENDPOINT_NOT_REPORTED。",
        "D.数值+单位": "多数 CharacterizationFeature 行的 feature_value_refs/signal_quantity_ref 为空，"
                       "且 QuantityRecord 未与特征建立关系边；只有出口确实给出绑定时才显示数值。",
    },
    "table_rules": {
        "只填真实已抽取信息": "缺失的数值/单位/条件留空并写明“未通过关系给出”或“本轮未抽得数值”，不推测补全",
        "数值/单位解析": "优先 fields.raw_value/raw_unit；否则只在归一标签或原文表述含唯一数值时解析；多值行不选边，"
                        "全部列入“数值候选”并在“解析依据”说明原因；化学式/同位素/样品标签数字与公式文本不参与解析",
        "attributes={}实体": "先按出口中真实存在的 Relation 关联展示，其次按记录自身的 *_ref/parameter_refs 等字段引用关联；"
                            "两者都没有时标注“无明确关系，未擅自绑定”，不做名称相似度匹配",
        "知识来源类别": "本研究实验结果（作者陈述/直接观测）/ 外部文献引用 / 作者解释（文内推断），来自 record.origin 与 record_type",
        "专家知识定义绑定": "record.vocabulary_ref + mapping_status，说明抽取时使用的专家词条语义，不等同事实正确",
        "证据": "element_id + page/locator + 原文（有 quote 用 quote，否则用出口记录的 IR 摘录；无引文时明确写出）",
    },
    "tables": {letter: {"sheet_name": name, "rows": len(rows),
                        "columns": list(rows[0]) if rows else [], "csv": str(OUT / f"{name}.csv"),
                        "jsonl": str(OUT / f"{name}.jsonl"),
                        "csv_sha256": sha(OUT / f"{name}.csv")}
               for letter, (name, rows) in sorted(tables.items())},
    "row_census": {letter: collections.Counter(r.get("文献编号") for r in rows).most_common()
                   for letter, (_, rows) in sorted(tables.items())},
    "cross_checks": {
        "出口records": len(records), "出口relations": len(relations), "出口evidence": len(evidence),
        "表B+C+D+E+F+I+J事实行数": len(rows_bf),
        "表G行数应等于出口Relations": {"表G": len(tables["G"][1]), "出口": len(relations),
                                     "一致": len(tables["G"][1]) == len(relations)},
        "表H行数": len(tables["H"][1]),
        "表H拆分": collections.Counter(r["缺口类型"] for r in tables["H"][1]).most_common(),
        "表中记录ID全部来自出口": not bad_ref,
        "无证据行的数量": empty_source,
        "标注为未擅自绑定的行": unbound,
        "数值凭空生成": invented,
        "凭空数值闸门自检": self_test,
        "J表化学位移凭空生成": j_bad_shift,
        "凭空位移闸门自检": self_test_j,
        "凭空位移闸门未观测项": _j_unobservable,
        "出口记录未出现在表中": missing_records,
        "出口关系未出现在表中": missing_relations,
        "关联方式分布": dict(bind_route),
        "字段引用命中情况": dict(ref_census),
        "表F解析依据分布": collections.Counter(str(r.get("解析依据")) for r in tables["F"][1]).most_common(),
        "各表数值列填充率": {
            "F有数值": f"{sum(1 for r in tables['F'][1] if r['数值'])}/{len(tables['F'][1])}",
            "F有候选": f"{sum(1 for r in tables['F'][1] if r['数值候选'])}/{len(tables['F'][1])}",
            "D有数值": f"{sum(1 for r in tables['D'][1] if r['数值+单位'] != '本轮未抽得数值')}/{len(tables['D'][1])}",
            "C有关联数值": f"{sum(1 for r in tables['C'][1] if r['关联数值'])}/{len(tables['C'][1])}",
            "B有负载量": f"{sum(1 for r in tables['B'][1] if r['负载量'])}/{len(tables['B'][1])}",
            "J有化学位移": f"{sum(1 for r in tables['J'][1] if not str(r['化学位移']).startswith('本轮未抽得数值'))}"
                          f"/{len(tables['J'][1])}",
            "E有温度或压力": f"{sum(1 for r in tables['E'][1] if r['温度'] or r['压力'])}/{len(tables['E'][1])}",
        },
        "jsonl重算与写入行数一致": recount == {letter: len(rows) for letter, (_, rows) in tables.items()},
    },
    "xlsx": str(xlsx), "xlsx_sha256": sha(xlsx), "xlsx_sheets": list(book.sheetnames),
}
(OUT / "tables_manifest.json").write_text(json.dumps(tables_manifest, ensure_ascii=False, indent=1, default=str),
                                          encoding="utf-8")
print(json.dumps({"tables": {letter: written[letter]["rows"] for letter in sorted(written)},
                  "columns_A": len(tables["A"][1][0]),
                  "数值凭空生成": invented,
                  "凭空数值闸门自检": self_test,
                  "J表化学位移凭空生成": j_bad_shift,
                  "凭空位移闸门自检": self_test_j,
                  "各表数值列填充率": tables_manifest["cross_checks"]["各表数值列填充率"],
                  "关联方式分布": dict(bind_route),
                  "字段引用命中情况": {k: v for k, v in sorted(ref_census.items()) if v},
                  "无证据行": empty_source,
                  "未擅自绑定行": unbound,
                  "出口记录未出现在表中": missing_records,
                  "出口关系未出现在表中": missing_relations,
                  "xlsx_bytes": xlsx.stat().st_size}, ensure_ascii=False, indent=1))
if (invented or missing_records or missing_relations or j_bad_shift
        or not all(self_test.values())
        or any(v is False for v in self_test_j.values())):
    raise SystemExit("U12d 表格验收失败：存在凭空数值/凭空化学位移或出口内容未进入表格")
if not tables_manifest["cross_checks"]["jsonl重算与写入行数一致"] or empty_source:
    raise SystemExit("U12d 表格验收失败：重算不一致/无证据事实行")
