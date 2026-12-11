"""P5-S02.6 FINAL T03 —— 科学实体归一化与知识融合（离线，0 次 LLM 调用）

从 U12c 最终出口（output_s026/final_knowledge）出发，建立三层对应关系：

    原始抽取记录 → 统一科学实体 → 独立科学事实及关系

依据 v0.4 Schema 的 entity_resolution 契约：
    deduplication_key_fields = [normalized_surface_form, proposed_entity_type,
                                local_context, source_document_id]
    merge_rule = never_auto_merge; emit_possible_duplicate_link_for_review

因此本模块只在"身份维度全部一致"时合并，任何一轴不同都保留为独立实体并写明原因；
名称相同绝不构成合并理由。同一实体的不同条件/结果保持为不同事实；
同一证据被多条记录重复引用时只计一次。

产物写入 output_s026/entities/，不改动 final_knowledge 与任何历史 Run。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import pathlib
import re
import unicodedata
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
CHAIN = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
SRC = pathlib.Path(os.environ.get("P5_T03_SOURCE_DIR") or CHAIN / "final_knowledge")
OUT = pathlib.Path(os.environ.get("P5_T03_OUT_DIR") or CHAIN / "entities")
PREP = pathlib.Path(os.environ.get("P5_PREPROCESSED_DIR") or os.environ.get("P5_IR_ROOT")
                    or PILOT / "output_s026_u11e")

# ---------------------------------------------------------------- 身份维度口径

# record_type → 概念层（不同概念层不得互相合并）
ENTITY_CLASS = {
    "CatalystSample": "SAMPLE",
    "Catalyst": "SAMPLE",
    "Support": "COMPONENT",
    "Promoter": "COMPONENT",
    "CatalystComponent": "COMPONENT",
    "PreparationProcess": "PROCESS",
    "CharacterizationProcess": "MEASUREMENT_EVENT",
    "CharacterizationFeature": "FEATURE",
    # v0.4 里 PeakSignal `extends: CharacterizationFeature`，按契约自己的继承声明同层归类（不是新造语义）。
    "PeakSignal": "FEATURE",
    "PerformanceTest": "PERFORMANCE_TEST",
    "ConditionSet": "CONDITION",
    "Measurement": "VALUE",
    "QuantityRecord": "VALUE",
    "Observation": "OBSERVATION",
    "PropertyObservation": "OBSERVATION",
    "Claim": "EPISTEMIC",
    "Evidence": "EPISTEMIC",
}
# 只有这些概念层进入"统一科学实体"（对象层）。
# FEATURE/VALUE/OBSERVATION/CONDITION/EPISTEMIC 是"对某对象的断言"，归事实层；
# 两层必须互斥，否则同一条记录会在实体数和事实数里各算一次。
ENTITY_LAYERS = {"SAMPLE", "COMPONENT", "PROCESS", "MEASUREMENT_EVENT", "PERFORMANCE_TEST"}
FACT_LAYERS = {"FEATURE", "VALUE", "OBSERVATION", "CONDITION", "EPISTEMIC"}
# 事实的主语必须是这些对象层实体（不把事实挂到"表征过程"上当样品身份）
HOST_LAYERS = {"SAMPLE", "COMPONENT", "PERFORMANCE_TEST"}

# 通用称谓：不指代某一个具体样品，同名也不得合并（"spent catalyst" 可能来自不同批次/不同样品）
GENERIC_LABEL_RE = re.compile(
    r"^(?:the\s+)?(?:as[-\s]made|fresh|used|spent|calcined|reduced|reduced\s+spent|reference|commercial|"
    r"parent|typical|all|these|our)?\s*"
    r"(?:catalyst|catalysts|sample|samples|support|supports|material|materials|zeolite|zeolites|electrode|"
    r"film|powder|oxide|composite|nanosheet|nanosheets)s?$", re.I)
# 骨架类型代码（material class，不是某一批具体样品）
FRAMEWORK_CODES = {"mww", "bea", "mfi", "fau", "cha", "fer", "mtw", "afi", "mre", "moz",
                   "svp", "sod", "lta", "gds", "*bea", "mcm22", "mcm41", "mcm49", "mcm56",
                   "itq2", "zsm5", "beta", "zeolity"}
# 制备原料 / 溶剂 / 模板剂 / 沉淀剂：它们不是最终样品的活性组分
RAW_MATERIAL_TOKENS = [
    (r"cyclohexylamine|\bosda\b|structure[-\s]directing|template", "STRUCTURE_DIRECTING_AGENT"),
    (r"boric\s+acid|\bh3bo3\b", "PRECURSOR_REAGENT"),
    (r"silica\s+sol|tetraethyl\s+orthosilicate|\bteos\b|sodium\s+silicate", "SILICA_SOURCE"),
    (r"sodium\s+aluminate|\bnaalo2\b|aluminum\s+(?:nitrate|isopropoxide)", "ALUMINA_SOURCE"),
    (r"sodium\s+hydroxide|\bnaoh\b|tetraethylammonium|\btea\b|ammonium\s+hydroxide", "MINERALIZER_BASE"),
    (r"deionized\s+water|\bh2o\b|water|ethanol|acetone|toluene|\bhexane\b", "SOLVENT"),
    (r"surfactant|ctab|tetramethylammonium|\btma\b", "SURFACTANT"),
    (r"nitrogen|\bn2\b|argon|\bar\b|air|oxygen|\bo2\b|hydrogen|\bh2\b", "ATMOSPHERE_GAS"),
]
# 处理前后状态：同名不同状态必须是不同实体
STATE_TOKENS = [
    ("SPENT", r"spent|after\s+(?:the\s+)?(?:reaction|test)|used\s+catalyst|post[-\s]reaction|recycled\s+sample"),
    ("CALCINED", r"calcin(?:e|ed|ing)|dehydroxylat|after\s+calcination|proton\s+form|\bh[-\s]?zeolite"),
    ("AS_MADE", r"as[-\s]?made|as[-\s]?synthes|uncalcined|before\s+calcination|as[-\s]prepared\s+sample"),
    ("REDUCED", r"reduc(?:e|ed|tion)\s+(?:at|prior|treatment)|prereduced|\bh2[-\s]treated"),
    ("SWOLLEN", r"swoll(?:en|ed)|delaminat|exfoliat|desilicat"),
    ("FRESH", r"\bfresh\b|freshly\s+prepared"),
]
CONTROL_TOKENS = r"benchmark|reference\s+(?:sample|catalyst)|commercial|control\s+sample|without\s+the\s+catalyst|blank"
EXTERNAL_HINT = r"literature|previously reported|ref\.\s*\d|et\s+al\.|according\s+to"

PUA_RE = re.compile(r"[\ue000-\uf8ff]")
QUANT_RE = re.compile(r"([-−+]?\d+(?:[.,]\d+)?)\s*([A-Za-zµ°%][A-Za-z0-9µ°%/\.\-–—·^]{0,14})?")

# 单位 → (量纲, 换算到基准单位的乘数, 基准单位)
UNIT_RULES = [
    ("MPa", "pressure", 1e6, "Pa"), ("mPa", "pressure", 1e-3, "Pa"), ("kPa", "pressure", 1e3, "Pa"),
    ("bar", "pressure", 1e5, "Pa"), ("atm", "pressure", 101325.0, "Pa"), ("Pa", "pressure", 1.0, "Pa"),
    ("Torr", "pressure", 133.322, "Pa"),
    ("°C", "temperature", 1.0, "K"), ("degC", "temperature", 1.0, "K"), ("C", "temperature", 1.0, "K"),
    ("K", "temperature", 1.0, "K"),
    ("wt%", "mass_fraction", 1.0, "%"), ("wt %", "mass_fraction", 1.0, "%"), ("vol%", "fraction", 1.0, "%"),
    ("%", "fraction", 1.0, "%"),
    ("m2/g", "specific_area", 1.0, "m2/g"), ("m²/g", "specific_area", 1.0, "m2/g"),
    ("m^2/g", "specific_area", 1.0, "m2/g"),
    ("cm3/g", "specific_volume", 1.0, "cm3/g"), ("cm³/g", "specific_volume", 1.0, "cm3/g"),
    ("mL/g", "specific_volume", 1.0, "cm3/g"),
    ("kJ/mol", "molar_energy", 1e3, "J/mol"), ("eV", "energy", 1.602176634e-19, "J"),
    ("cm-1", "wavenumber", 1.0, "cm-1"), ("cm–1", "wavenumber", 1.0, "cm-1"),
    ("h-1", "frequency", 1.0, "1/h"), ("h–1", "frequency", 1.0, "1/h"), ("h⁻¹", "frequency", 1.0, "1/h"),
    ("min-1", "frequency", 60.0, "1/h"), ("mL/min", "flow", 1.0, "mL/min"),
    ("h", "time", 1.0, "h"), ("min", "time", 1.0 / 60, "h"), ("s", "time", 1.0 / 3600, "h"),
    ("d", "time", 24.0, "h"), ("°", "angle", 1.0, "deg"), ("deg", "angle", 1.0, "deg"),
    ("fold", "ratio", 1.0, "fold"),
]
UNIT_EXACT = {u: (d, f, b) for u, d, f, b in UNIT_RULES}
_by_lower = collections.defaultdict(set)
for _u, _t in UNIT_EXACT.items():
    _by_lower[_u.lower()].add(_t)
# 大小写折叠后有多种含义的（MPa=1e6 Pa 与 mPa=1e-3 Pa）不参与无大小写回退：
# 宁可标注"单位未识别"，也不能把 4 MPa 读成 4 mPa。
UNIT_LOWER = {k: next(iter(v)) for k, v in _by_lower.items() if len(v) == 1}
# 温度是"偏移"而非"乘数"，单独处理
OFFSET_UNITS = {"°c", "degc", "c"}


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def norm_ws(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def surf_key(text) -> str:
    """表面形式的归一化键：只统一书写，不改变词义。

    去 NFKC 兼容字符（含上标/连字符变体）、去私有区字形（历史 OCR 残留）、
    去空白与标点、转小写。归一化只用于比较，原文 surface_form 一律保留。
    """
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = PUA_RE.sub("", t)
    t = re.sub(r"[\s\-_./\\,;:()\[\]{}'\"’‘“”+*=~]", "", t).lower()
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", t)


def canon_unit(unit_raw: str) -> tuple[str, float, str] | None:
    if not unit_raw:
        return None
    u = unicodedata.normalize("NFKC", unit_raw).strip().rstrip(".·")
    u = re.sub(r"\s+", " ", u)
    for cand in (u, u.replace(" ", "")):
        hit = UNIT_EXACT.get(cand) or UNIT_LOWER.get(cand.lower())
        if hit:
            return hit
    if u.lower() in OFFSET_UNITS:
        return ("temperature", 1.0, "K")
    return None


def canonical_quantity(value: float, unit_raw: str | None) -> tuple[str, float, str] | None:
    """把 (数值, 书写单位) 折成 (量纲, 基准值, 基准单位)；40 bar 与 4 MPa 必须落到同一基准值。"""
    if unit_raw is None:
        return None
    hit = canon_unit(unit_raw)
    if not hit:
        return None
    dim, factor, base = hit
    if dim == "temperature" and base == "K" and unit_raw.strip().lower() in OFFSET_UNITS | {"°c", "degc", "c"}:
        return (dim, round(value + 273.15, 4), base)
    return (dim, round(value * factor, 6), base)


def parse_quantities(text: str) -> list[dict]:
    """从自由文本里抽数值+单位。单位必须紧跟数值，否则宁可漏抽也不臆造。"""
    out, seen = [], set()
    t = unicodedata.normalize("NFKC", PUA_RE.sub("", str(text or "")))
    for m in QUANT_RE.finditer(t):
        try:
            v = float(m.group(1).replace(",", ".").replace("−", "-"))
        except ValueError:
            continue
        unit = (m.group(2) or "").strip()
        cq = canonical_quantity(v, unit) if unit else None
        rec = {"value_raw": m.group(1), "unit_raw": unit,
               "canonical": list(cq) if cq else None,
               "verbatim": norm_ws(m.group(0))}
        key = (rec["verbatim"],)
        if key not in seen:
            seen.add(key)
            out.append(rec)
    return out[:12]


def row_quantities(row: dict) -> list[dict]:
    """数值口径：fields.raw_value/raw_unit 优先，取不到才从文本里解析。"""
    f = row.get("fields") or {}
    if f.get("raw_value") is not None:
        raw = norm_ws(str(f.get("raw_value")))
        try:
            cq = canonical_quantity(float(raw.replace(",", ".").rstrip("%")),
                                    f.get("raw_unit") or ("%" if raw.endswith("%") else ""))
        except ValueError:
            cq = None
        if cq:
            return [{"value_raw": raw, "unit_raw": f.get("raw_unit") or "",
                     "canonical": list(cq), "verbatim": norm_ws(f"{raw} {f.get('raw_unit') or ''}")}]
    return parse_quantities(text_of(row))


def detect_state(text: str) -> str:
    low = str(text or "").lower()
    for name, pat in STATE_TOKENS:
        if re.search(pat, low):
            return name
    return "UNSTATED"


def detect_role(record_type: str, text: str, entity_class: str) -> str:
    low = str(text or "").lower()
    if entity_class == "COMPONENT":
        for pat, name in RAW_MATERIAL_TOKENS:
            if re.search(pat, low):
                return "PREPARATION_RAW_MATERIAL:" + name
        if record_type == "Support" or re.search(r"support|carrier", low):
            return "SUPPORT"
        if record_type == "Promoter" or re.search(r"promot", low):
            return "PROMOTER"
        if re.search(r"\bni\b|\bpd\b|\bpt\b|\bcu\b|\bco\b|\bmo\b|\bwn\b|metal\s+load|active\s+metal", low):
            return "ACTIVE_METAL_CANDIDATE"
        return "UNRESOLVED_COMPONENT_ROLE"
    if re.search(CONTROL_TOKENS, low):
        return "CONTROL_OR_BENCHMARK"
    if re.search(EXTERNAL_HINT, low):
        return "EXTERNAL_LITERATURE_REF"
    return "OWN_SAMPLE" if entity_class == "SAMPLE" else "UNSPECIFIED"


def specificity(record_type: str, surface: str, label: str, origin: str) -> str:
    """骨架/材料类别 vs 本文具体样品：MWW 是骨架类型，MCM-56 是材料名，
    只有落在样品层且有本文语境时才判为 CONCRETE_SAMPLE。"""
    key = surf_key(surface) or surf_key(label)
    if key in FRAMEWORK_CODES or re.fullmatch(r"[*][a-z]{3}", key or "   "):
        return "FRAMEWORK_TYPE"
    if origin == "EXTERNAL_REFERENCE":
        return "EXTERNAL_LITERATURE_OBJECT"
    if record_type in ("CatalystSample", "Catalyst", "PerformanceTest"):
        return "CONCRETE_SAMPLE" if key in FRAMEWORK_CODES or key else "MATERIAL_TYPE"
    if key in {"zeolite", "catalyst", "support", "metal", "oxide", "nanoparticle"}:
        return "MATERIAL_TYPE"
    return "NAMED_OBJECT"


def text_of(row: dict) -> str:
    f = row.get("fields") or {}
    return norm_ws(" ".join(str(x) for x in
                            [row.get("surface_form"), row.get("canonical_label"),
                             f.get("basis"), f.get("property_ref"), f.get("raw_condition_text"),
                             f.get("feature_label"), f.get("measured_registry_terms")] if x))


def row_identity(row: dict) -> str:
    """抽取轮次：record_id 前缀里带着恢复轮次标记，融合层必须原样保留。"""
    rid = str(row.get("record_id") or "")
    m = re.match(r"^((?:R\d+(?:_S\d+)*(?:_R\d+)*)_(?:S\d+|P\d+)[A-Za-z0-9_]*)?_", rid)
    rounds = sorted(set(re.findall(r"directed_R\d+|first_pass|targeted[_a-z]*|repair[_a-z]*",
                                   ",".join(row.get("lineage") or []))))
    prefix = m.group(1) if (m and m.group(1)) else None
    return "+".join([x for x in [prefix] + rounds if x]) or "first_pass"


# ---------------------------------------------------------------- 融合主流程

def build_entities(rows: list[dict]) -> tuple[list[dict], dict]:
    """按身份维度分组；任何一轴不同即保持独立实体。"""
    groups: dict[tuple, list[dict]] = collections.defaultdict(list)
    skipped = []
    for row in rows:
        layer = ENTITY_CLASS.get(row["record_type"])
        if layer is None:
            skipped.append({"row_uid": row["row_uid"], "reason": "RECORD_TYPE_NOT_IN_CLASS_TABLE",
                            "record_type": row["record_type"]})
            continue
        if layer not in ENTITY_LAYERS:
            continue
        surface = row.get("surface_form") or ""
        label = row.get("canonical_label") or ""
        key = (row["document_id"], layer,
               specificity(row["record_type"], surface, label, str(row.get("origin"))),
               detect_state(surface + " " + label),
               str(row.get("origin") or "UNSTATED"),
               surf_key(surface) or surf_key(label))
        groups[key].append(row)

    entities, audit = [], collections.Counter()
    seq: dict[str, int] = collections.Counter()
    for (doc, layer, spec, state, origin, skey), members in sorted(groups.items()):
        generic = bool(skey and GENERIC_LABEL_RE.match(norm_ws(members[0].get("surface_form")
                                                          or members[0].get("canonical_label") or "")))
        if generic and len(members) > 1:
            audit["generic_label_splits"] += len(members)
            units = [([m], "KEPT_SEPARATE_GENERIC_LABEL") for m in members]
        else:
            units = [(members, None)]
        for mem, forced in units:
            rec_types = sorted({m["record_type"] for m in mem})
            rounds = sorted({row_identity(m) for m in mem})
            anchors_raw = [a for m in mem for a in (m.get("anchors") or [])]
            distinct = {}
            for a in anchors_raw:
                distinct[(a.get("element_id"), a.get("locator"))] = a
            roles = sorted({detect_role(m["record_type"], text_of(m), layer) for m in mem})
            # 同键但记录属性互相矛盾 → 不合并，拆成 AMBIGUOUS 独立实体
            comps = sorted({surf_key(json.dumps(m.get("fields") or {}, ensure_ascii=False, sort_keys=True))
                            for m in mem if (m.get("fields") or {})})
            conflict = len(comps) > 1 and len(mem) > 1
            status = forced or "SINGLETON"
            merge_basis = None
            if forced:
                audit["kept_separate_generic"] += 1
            elif conflict:
                status = "KEPT_SEPARATE_ATTRIBUTE_CONFLICT"
                audit["attribute_conflict_splits"] += 1
            elif len(mem) > 1:
                status = "MERGED_DUPLICATE_RECORDS"
                merge_basis = {"dedup_key_fields": ["source_document_id", "entity_layer", "specificity",
                                                    "sample_state", "origin", "normalized_surface_form"],
                               "dedup_key": [doc, layer, spec, state, origin, skey],
                               "record_types_within_group": rec_types}
                audit["merged_groups"] += 1
            seq[doc] += 1
            entities.append({
                "entity_id": f"ENT-{doc}-{seq[doc]:04d}",
                "document_id": doc,
                "entity_layer": layer,
                "specificity": spec,
                "sample_state": state,
                "origin_class": origin,
                "role_class": roles,
                "surface_form": mem[0].get("surface_form") or mem[0].get("canonical_label"),
                "normalized_surface_form": skey,
                "mapping_status": status,
                "merge_basis": merge_basis,
                "kept_separate_reason": (
                    "名称是通用称谓（如 spent catalyst），不指代某一个具体样品，按 never_auto_merge 逐条保留"
                    if forced else ("同键记录的 fields 属性互不一致，按 never_auto_merge 保留原记录"
                                    if conflict else None)),
                "identity_note": ("名称既是骨架/材料类型也用作作者自制样品的通称；文献未给批次标签，故不按批次拆分"
                                  if spec == "FRAMEWORK_TYPE" and origin == "AUTHOR_STATED" else None),
                "member_record_row_uids": [m["row_uid"] for m in mem],
                "member_record_ids": [m["record_id"] for m in mem],
                "member_record_types": rec_types,
                "member_extraction_rounds": rounds,
                "member_lineage": {m["record_id"]: row_identity(m) for m in mem},
                "attribute_fields": {m["record_id"]: (m.get("fields") or {}) for m in mem
                                     if (m.get("fields") or {})},
                "evidence_anchor_mentions": len(anchors_raw),
                "evidence_anchors_distinct": list(distinct.values()),
                "profile_ids": sorted({m.get("profile_id") for m in mem if m.get("profile_id")}),
                "chunk_ids": sorted({str(m.get("chunk_id")) for m in mem}),
            })
            audit["entity_member_rows_total"] += len(mem)
    return entities, {"grouping_audit": dict(audit), "unclassified_rows": skipped}


def duplicate_candidate_links(entities: list[dict]) -> list[dict]:
    """不合并但需要专家裁定的疑似重复：给出阻断合并的具体维度。"""
    links, by_doc = [], collections.defaultdict(list)
    for e in entities:
        by_doc[e["document_id"]].append(e)
    for doc, es in by_doc.items():
        for i in range(len(es)):
            for j in range(i + 1, len(es)):
                a, b = es[i], es[j]
                shared = ({(x.get("element_id"), x.get("locator")) for x in a["evidence_anchors_distinct"]}
                          & {(x.get("element_id"), x.get("locator")) for x in b["evidence_anchors_distinct"]})
                same_name = a["normalized_surface_form"] and a["normalized_surface_form"] == b["normalized_surface_form"]
                near = (not same_name) and a["normalized_surface_form"] and b["normalized_surface_form"] \
                    and (a["normalized_surface_form"] in b["normalized_surface_form"]
                         or b["normalized_surface_form"] in a["normalized_surface_form"])
                axes = [ax for ax, x, y in (("entity_layer", a["entity_layer"], b["entity_layer"]),
                                            ("specificity", a["specificity"], b["specificity"]),
                                            ("sample_state", a["sample_state"], b["sample_state"]),
                                            ("origin_class", a["origin_class"], b["origin_class"]))
                        if x != y]
                same_layer = a["entity_layer"] == b["entity_layer"]
                generic = [x for x in (a, b) if x["mapping_status"] == "KEPT_SEPARATE_GENERIC_LABEL"]
                blocked = axes or (["GENERIC_LABEL_NOT_IDENTIFYING_ONE_SAMPLE"] if generic
                                   else ["NONE_BUT_NAMES_DIFFER"])
                # 概念层不同（如 XRD 表征过程 vs XRD 特征峰）不是"同一实体的重复"，不发候选
                if same_layer and (same_name or (near and shared)):
                    links.append({
                        "document_id": doc,
                        "entity_a": a["entity_id"], "surface_a": a["surface_form"],
                        "layer_a": a["entity_layer"], "state_a": a["sample_state"], "origin_a": a["origin_class"],
                        "entity_b": b["entity_id"], "surface_b": b["surface_form"],
                        "layer_b": b["entity_layer"], "state_b": b["sample_state"], "origin_b": b["origin_class"],
                        "similarity": "IDENTICAL_NORMALIZED_NAME" if same_name
                        else "NAME_CONTAINMENT_WITH_SHARED_EVIDENCE",
                        "blocking_axes": blocked,
                        "shared_evidence_anchors": [f"{e}:{l}" for e, l in sorted(shared)],
                        "decision_for_expert": "同一实体的重复抽取（应合并）/ 不同批次或不同来源（应保持独立）",
                        "auto_merged": False,
                    })
    return links


def host_lookup(entities: list[dict], relations: list[dict]) -> tuple[dict, dict]:
    row2ent = {uid: e["entity_id"] for e in entities for uid in e["member_record_row_uids"]}
    adj = collections.defaultdict(list)
    for r in relations:
        if r.get("subject_row_uid") and r.get("object_row_uid"):
            adj[r["subject_row_uid"]].append(r["object_row_uid"])
            adj[r["object_row_uid"]].append(r["subject_row_uid"])
    return row2ent, adj


def find_host(row: dict, row2host: dict, adj: dict) -> str | None:
    """沿关系图最多两跳找样品/组分实体；找不到就明确留空，不把事实硬挂到别的样品上。"""
    if row["row_uid"] in row2host:
        return row2host[row["row_uid"]]
    frontier = [row["row_uid"]]
    for _ in (1, 2):
        nxt = []
        for uid in frontier:
            for nb in adj.get(uid, []):
                if nb in row2host:
                    return row2host[nb]
                nxt.append(nb)
        frontier = nxt
    return None


def condition_signature(row: dict) -> str:
    """必要条件口径：只认记录自己的条件字段；解析不出就如实标注，不拿样品名充当条件。"""
    f = row.get("fields") or {}
    txt = norm_ws(" ".join(str(b) for b in (f.get("atmosphere"), f.get("temperature"), f.get("pressure"),
                                            f.get("duration"), f.get("feed_composition"),
                                            f.get("raw_condition_text")) if b))
    q = parse_quantities(txt)
    return "|".join(sorted({f"{c[0]}={c[1]:g}{c[2]}" for x in q if x.get("canonical")
                            for c in [x["canonical"]]})) or (
        "NO_CONDITION_STATED" if not txt else "UNPARSED:" + surf_key(txt)[:24])


def ir_element_texts() -> dict[str, dict[str, str]]:
    """读 Document IR 的元素原文（只读）。读不到预处理清单就返回空表，由调用方如实标注缺口。"""
    manifest = PREP / "preprocessing_manifest.json"
    if not manifest.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    for entry in json.loads(manifest.read_text(encoding="utf-8")).get("documents") or []:
        doc, rel = entry.get("document_id"), entry.get("document_ir")
        if not doc or not rel:
            continue
        path = PILOT / rel
        if not path.exists():
            continue
        ir = json.loads(path.read_text(encoding="utf-8"))
        out[doc] = {e["element_id"]: norm_ws(e.get("text")) for e in (ir.get("elements") or [])}
    return out


HOST_LAYER_PREF = {"SAMPLE": 0, "PERFORMANCE_TEST": 1, "COMPONENT": 2}
SENT_SPLIT = re.compile(r"(?<=[.;])\s+")


def pick_host(text_key: str, hosts: list[tuple[str, str]], ent_by_id: dict):
    """在一段归一化文本里找样品/组分名：唯一才认，多个互不包含的名字返回歧义。"""
    names = {sk for _, sk in hosts if len(sk) >= 4 and sk in text_key}
    if not names:
        return None, ""
    names -= {sk for sk in names if any(sk != o and sk in o for o in names)}   # 长名覆盖短名
    if len(names) > 1:
        return None, "+".join(sorted(names))
    sk = next(iter(names))
    eid = sorted([e for e, k in hosts if k == sk],
                 key=lambda x: (HOST_LAYER_PREF.get(ent_by_id[x]["entity_layer"], 9),
                                ent_by_id[x]["specificity"] != "CONCRETE_SAMPLE", x))[0]
    return eid, sk


def sentence_window_host(row: dict, hosts: list[tuple[str, str]], ent_by_id: dict):
    """记录自己的逐字文本落在哪句，就看那句里的样品名——段落里提到几个样品都不影响。"""
    found, names = False, set()
    for cand in (row.get("surface_form"), row.get("canonical_label")):
        skey = surf_key(cand)
        if len(skey) < 4:
            continue
        for txt in row.get("_anchor_texts") or []:
            for sent in SENT_SPLIT.split(txt):
                k = surf_key(sent)
                if len(k) < 4 or skey not in k:
                    continue
                found = True
                _, nm = pick_host(k, hosts, ent_by_id)
                if nm:
                    names.add(nm)
        if found:
            break
    if not found:
        return None, "NO_SENTENCE_CONTAINING_RECORD_TEXT", ""
    if not names:
        return None, "NO_SAMPLE_NAME_IN_RECORD_SENTENCE", ""
    if len(names) > 1 or any("+" in n for n in names):
        flat = sorted({x for n in names for x in n.split("+") if x})
        return None, "AMBIGUOUS_SAMPLE_IN_SENTENCE", "+".join(flat)
    sk = next(iter(names))
    return next(e for e, k in hosts if k == sk), "VERBATIM_NAME_IN_RECORD_SENTENCE", sk


def host_by_evidence(row: dict, hosts: list[tuple[str, str]],
                     ent_by_id: dict) -> tuple[str | None, str, str]:
    """按证据定主语：只有该记录自己引用的元素原文里逐字出现了样品/组分名才算挂上。

    出现多个互不包含的名称时判为歧义并保持未挂接——宁可不挂，也不能把事实安到别的样品上。
    """
    if not hosts:
        return None, "NO_HOST_ENTITY_FOR_DOCUMENT", ""
    key = surf_key(" ".join(row.get("_anchor_texts") or []))
    if not key:
        return None, "NO_IR_TEXT_FOR_ANCHORS", ""
    eid, sk = pick_host(key, hosts, ent_by_id)
    if sk and "+" in sk:
        return None, "AMBIGUOUS_MULTIPLE_SAMPLES_IN_CITED_EVIDENCE", sk
    if eid:
        return eid, "VERBATIM_NAME_IN_CITED_EVIDENCE", sk
    return None, "NO_SAMPLE_NAME_IN_CITED_EVIDENCE", ""


def resolve_host(row: dict, row2host: dict, adj: dict, hosts: list[tuple[str, str]],
                 ent_by_id: dict) -> tuple[str | None, str, str]:
    host = find_host(row, row2host, adj)
    if host:
        return host, "RELATION_WALK", host
    host, method, extra = sentence_window_host(row, hosts, ent_by_id)
    if host:
        return host, method, extra
    if method == "AMBIGUOUS_SAMPLE_IN_SENTENCE":
        return None, method, extra
    return host_by_evidence(row, hosts, ent_by_id)


def build_facts(rows: list[dict], entities: list[dict], relations: list[dict],
                epistemic_out: list[dict],
                ir_texts: dict[str, dict[str, str]]) -> tuple[list[dict], dict]:
    _, adj = host_lookup(entities, relations)
    row2host = {uid: e["entity_id"] for e in entities if e["entity_layer"] in HOST_LAYERS
                for uid in e["member_record_row_uids"]}
    ent_by_id = {e["entity_id"]: e for e in entities}
    hosts_by_doc = collections.defaultdict(list)
    for e in entities:
        if e["entity_layer"] in HOST_LAYERS:
            hosts_by_doc[e["document_id"]].append((e["entity_id"], e["normalized_surface_form"]))
    groups: dict[tuple, list[dict]] = collections.defaultdict(list)
    methods = collections.Counter()
    group_methods: dict[tuple, collections.Counter] = collections.defaultdict(collections.Counter)
    for row in rows:
        layer = ENTITY_CLASS.get(row["record_type"])
        if layer not in FACT_LAYERS:
            continue
        texts = ir_texts.get(row["document_id"]) or {}
        row["_anchor_texts"] = [texts.get(a.get("element_id"), "") for a in (row.get("anchors") or [])]
        host, method, scope_extra = resolve_host(row, row2host, adj,
                                                 hosts_by_doc[row["document_id"]], ent_by_id)
        methods[method] += 1
        f = row.get("fields") or {}
        quants = row_quantities(row)
        prop = norm_ws(f.get("basis") or f.get("property_ref") or f.get("feature_kind")
                       or f.get("technique_ref") or row.get("canonical_label")
                       or row.get("surface_form") or "")
        cond_sig = condition_signature(row)
        value_sig = ("|".join(sorted({f"{c[0]}={c[1]:g}{c[2]}" for x in quants
                                      for c in [x["canonical"]] if c})) if quants else "")
        text_sig = surf_key(prop + " " + (row.get("canonical_label") or ""))[:48] if not value_sig else ""
        scope = host or f"UNRESOLVED:{method}:{scope_extra or 'NONE'}:chunk{row.get('chunk_id')}"
        key = (row["document_id"], layer, scope,
               surf_key(prop)[:32] or text_sig[:24], value_sig or text_sig, cond_sig)
        groups[key].append(row)
        group_methods[key][method] += 1

    facts, fseq = [], collections.Counter()
    for (doc, layer, host, prop_key, val_sig, cond_sig), members in sorted(groups.items()):
        anchors_raw = [a for m in members for a in (m.get("anchors") or [])]
        distinct = {}
        for a in anchors_raw:
            distinct[(a.get("element_id"), a.get("locator"))] = a
        quants = [q for m in members for q in row_quantities(m)]
        unresolved = host.startswith("UNRESOLVED:")
        meth = sorted(group_methods[(doc, layer, host, prop_key, val_sig, cond_sig)])
        facts.append({
            "fact_id": f"FACT-{doc}-{fseq[doc]:04d}",
            "document_id": doc,
            "fact_layer": layer,
            "entity_id": None if unresolved else host,
            "entity_surface": (ent_by_id.get(host) or {}).get("surface_form") if not unresolved else None,
            "anchor_status": ("NOT_ANCHORED:" + host.split(":")[1]) if unresolved else "ANCHORED",
            "anchor_method": None if unresolved else "+".join(meth),
            "anchor_candidates": host.split(":")[2] if unresolved and host.split(":")[2] != "NONE" else None,
            "anchor_scope": host if unresolved else None,
            "property_key": prop_key,
            "value_signature": val_sig,
            "condition_signature": cond_sig,
            "distinct_unit_writings": sorted({x["unit_raw"] for x in quants if x.get("unit_raw")}),
            "value_writings": [x["verbatim"] for x in quants][:8],
            "canonical_quantity": quants[0]["canonical"] if quants and quants[0].get("canonical") else None,
            "member_record_row_uids": [m["row_uid"] for m in members],
            "member_record_ids": [m["record_id"] for m in members],
            "member_record_types": sorted({m["record_type"] for m in members}),
            "member_extraction_rounds": sorted({row_identity(m) for m in members}),
            "dedup_status": "MERGED_DUPLICATE_ASSERTIONS" if len(members) > 1 else "SINGLE_ASSERTION",
            "evidence_anchor_mentions": len(anchors_raw),
            "evidence_anchors_distinct": list(distinct.values()),
        })
        if layer == "EPISTEMIC":
            epistemic_out.append(facts[-1])
        fseq[doc] += 1
    stats = {"fact_rows_total": sum(len(v) for v in groups.values()),
             "anchor_method_rows": dict(methods),
             "facts_merged": sum(1 for v in groups.values() if len(v) > 1)}
    return facts, stats


def project_relations(relations: list[dict], entities: list[dict],
                      facts: list[dict]) -> tuple[list[dict], dict]:
    row2ent, _ = host_lookup(entities, relations)
    row2fact = {uid: f["fact_id"] for f in facts for uid in f["member_record_row_uids"]}
    out, seen = [], collections.Counter()

    def end(uid):
        if uid in row2ent:
            return row2ent[uid], "ENTITY"
        if uid in row2fact:
            return row2fact[uid], "FACT"
        return None, "UNRESOLVED"

    for r in relations:
        s, s_kind = end(r.get("subject_row_uid"))
        o, o_kind = end(r.get("object_row_uid"))
        status = ("PROJECTED" if s and o else "PARTIAL" if (s or o) else "UNRESOLVED")
        seen[status] += 1
        anchors_raw = list(r.get("anchors") or [])
        distinct = {(a.get("element_id"), a.get("locator")) for a in anchors_raw}
        out.append({
            "relation_id": r["relation_id"],
            "document_id": r["document_id"],
            "predicate": r["predicate"],
            "subject_id": s, "subject_kind": s_kind,
            "subject_surface": r.get("subject_surface"), "subject_type": r.get("subject_type"),
            "subject_row_uid": r.get("subject_row_uid"),
            "object_id": o, "object_kind": o_kind,
            "object_surface": r.get("object_surface"), "object_type": r.get("object_type"),
            "object_row_uid": r.get("object_row_uid"),
            "direction": "SUBJECT_TO_OBJECT",
            "projection_status": status,
            "extraction_round": row_identity(r),
            "evidence_anchor_mentions": len(anchors_raw),
            "evidence_anchors_distinct": len(distinct),
        })
    dedup = collections.Counter((x["document_id"], x.get("subject_id"), x["predicate"],
                                 x.get("object_id")) for x in out if x["projection_status"] == "PROJECTED")
    return out, {"relation_projection": dict(seen),
                 "projected_relation_triples": len(dedup),
                 "projected_relation_rows_with_duplicate_triples": sum(v for v in dedup.values() if v > 1),
                 "relations_raw": len(out)}


# ---------------------------------------------------------------- 尺子自检

def controls() -> dict:
    """注入缺陷必须被抓住，合法样本必须放过。"""
    mk = lambda i, rt, sf, origin="AUTHOR_STATED", label="", fields=None: {
        "row_uid": f"CTL|p|001|{i}", "record_id": i, "document_id": "CTL", "record_type": rt,
        "surface_form": sf, "canonical_label": label, "origin": origin, "fields": fields or {},
        "anchors": [{"element_id": "CTL_p1_e0001", "locator": "page:1"}], "lineage": ["first_pass"],
        "profile_id": "p", "chunk_id": "001"}
    rows = [mk("A1", "CatalystSample", "MCM-56"), mk("A2", "CatalystSample", "MCM-\n56"),
            mk("A3", "CatalystSample", "MCM-56", origin="EXTERNAL_REFERENCE"),
            mk("A4", "CatalystSample", "spent MCM-56"),
            mk("A5", "CatalystSample", "ITQ-2"),
            mk("A6", "CatalystSample", "spent catalyst"),
            mk("A7", "Catalyst", "spent catalyst"),
            mk("B1", "CatalystComponent", "cyclohexylamine")]
    ents, _ = build_entities(rows)
    by = {e["surface_form"]: e for e in ents}
    merged = [e for e in ents if e["mapping_status"] == "MERGED_DUPLICATE_RECORDS"
              and e["normalized_surface_form"] == "mcm56"]
    c1 = bool(merged) and sorted(merged[0]["member_record_ids"]) == ["A1", "A2"]
    c2 = len([e for e in ents if "mcm56" in e["normalized_surface_form"]]) == 3   # 自有/外部/使用后各自独立
    c3 = all(e["mapping_status"] != "MERGED_DUPLICATE_RECORDS"
             for e in ents if e["origin_class"] == "EXTERNAL_REFERENCE")
    c4 = by.get("spent MCM-56", {}).get("sample_state") == "SPENT"
    c5 = any(x.startswith("PREPARATION_RAW_MATERIAL") for x in by["cyclohexylamine"]["role_class"])
    q1 = canonical_quantity(40, "bar")
    q2 = canonical_quantity(4, "MPa")
    q3 = canonical_quantity(25, "°C")
    q4 = canonical_quantity(298.15, "K")
    c6 = bool(q1 and q2 and abs(q1[1] - q2[1]) < 1e-6)
    c7 = bool(q3 and q4 and abs(q3[1] - q4[1]) < 1e-2)
    c8 = parse_quantities("483 m2 g−1") and parse_quantities("0.2 wt %")
    c9 = surf_key("MCM-56") == surf_key("MCM-\n56") and surf_key("Ni–Pd/CeO₂") == surf_key("NI-PD/CeO2")
    links = duplicate_candidate_links(ents)
    c10 = any(l["blocking_axes"] and {"origin_class", "sample_state"} & set(l["blocking_axes"]) for l in links)
    q5 = canonical_quantity(4, "mPa")
    c11 = bool(q1 and q5 and abs(q1[1] - q5[1]) > 1e3)
    texts = {"CTL": {"CTL_p1_e0010": "MCM-56 shows a BET surface area of 483 m2 g-1.",
                     "CTL_p1_e0011": "MCM-56 and ITQ-2 gave similar conversion.",
                     "CTL_p1_e0012": "The catalyst reached 98% conversion.",
                     "CTL_p1_e0013": "MCM-56 and ITQ-2 were tested. MCM-56 reached 100% conversion after 200 h.",
                     "CTL_p1_e0014": "MCM-56 and ITQ-2 reached 100% conversion after 200 h."}}
    frows = [dict(mk("F1", "QuantityRecord", "BET surface area", fields={"raw_value": "483", "raw_unit": "m2/g"}),
                  anchors=[{"element_id": "CTL_p1_e0010"}]),
             dict(mk("F2", "QuantityRecord", "conversion", fields={"raw_value": "30", "raw_unit": "%"}),
                  anchors=[{"element_id": "CTL_p1_e0011"}]),
             dict(mk("F3", "QuantityRecord", "conversion", fields={"raw_value": "98", "raw_unit": "%"}),
                  anchors=[{"element_id": "CTL_p1_e0012"}]),
             dict(mk("F4", "QuantityRecord", "100% conversion after 200 h",
                     fields={"raw_value": "100", "raw_unit": "%"}),
                  anchors=[{"element_id": "CTL_p1_e0013"}]),
             dict(mk("F5", "QuantityRecord", "100% conversion after 200 h",
                     fields={"raw_value": "100", "raw_unit": "%"}),
                  anchors=[{"element_id": "CTL_p1_e0014"}]),
             dict(mk("F6", "PropertyObservation", "cyclohexane oxidation rate"),
                  anchors=[{"element_id": "CTL_p1_e0012"}])]
    rels = [{"relation_id": "CTL-REL1", "document_id": "CTL", "predicate": "ABOUT_SAMPLE",
             "subject_row_uid": "CTL|p|001|F6", "object_row_uid": "CTL|p|001|A1",
             "anchors": [{"element_id": "CTL_p1_e0012", "locator": "page:1"}]}]
    facts_ctl, _ = build_facts(frows, ents, rels, [], texts)
    fc = {f["member_record_ids"][0]: f for f in facts_ctl}
    c12 = fc["F1"]["anchor_status"] == "ANCHORED" and fc["F1"]["entity_surface"] == "MCM-56"
    c13 = fc["F2"]["anchor_status"].startswith("NOT_ANCHORED:AMBIGUOUS")
    c14 = fc["F3"]["anchor_status"].startswith("NOT_ANCHORED:NO_SAMPLE_NAME")
    c15 = fc["F6"]["anchor_status"] == "ANCHORED" and fc["F6"]["anchor_method"] == "RELATION_WALK"
    c16 = fc["F4"]["anchor_status"] == "ANCHORED" and fc["F4"]["anchor_method"] == "VERBATIM_NAME_IN_RECORD_SENTENCE"
    c17 = fc["F5"]["anchor_status"] == "NOT_ANCHORED:AMBIGUOUS_SAMPLE_IN_SENTENCE"
    gen = [e for e in ents if e["surface_form"] == "spent catalyst"]
    c18 = len(gen) == 2 and all(e["mapping_status"] == "KEPT_SEPARATE_GENERIC_LABEL" for e in gen)
    c19 = any(any("GENERIC_LABEL" in x for x in l["blocking_axes"]) for l in links)
    return {"positive_merge_same_identity": c1,
            "external_reference_not_merged_with_own_sample": c3,
            "spent_state_not_merged_with_unstated": c4,
            "mcm56_splits_into_three_entities": c2,
            "raw_material_role_distinguished": c5,
            "pressure_unit_equivalence_40bar_eq_4mpa": c6,
            "temperature_unit_equivalence_25C_eq_298K": c7,
            "quantity_parser_finds_area_and_loading": bool(c8),
            "surface_normalization_bounded": c9,
            "duplicate_link_reports_blocking_axis": c10,
            "uppercase_mpa_not_read_as_millipascal": c11,
            "fact_anchored_only_to_sample_named_in_its_own_evidence": c12,
            "ambiguous_multi_sample_evidence_never_guesses_host": c13,
            "unnamed_sample_evidence_left_unanchored": c14,
            "relation_path_anchors_fact": c15,
            "sentence_window_resolves_paragraph_ambiguity": c16,
            "sentence_with_two_samples_stays_unanchored": c17,
            "generic_label_never_merged": c18,
            "generic_label_blocking_reason_emitted": c19,
            "controls_all_pass": all([c1, c2, c3, c4, c5, c6, c7, bool(c8), c9, c10, c11,
                                      c12, c13, c14, c15, c16, c17, c18, c19])}


# ---------------------------------------------------------------- 主入口

def load_jsonl(p: pathlib.Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def write_jsonl(p: pathlib.Path, rows: list[dict]) -> None:
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--documents", default="DOC009,FU003,FU001-SI1", help="逗号分隔；all 表示出口里的全部文献")
    args = ap.parse_args()

    ctl = controls()
    if not ctl["controls_all_pass"]:
        print(json.dumps({"result": "FAIL", "reason": "尺子自检未过", "controls": ctl}, ensure_ascii=False, indent=1))
        return 1

    records = load_jsonl(SRC / "records.jsonl")
    relations = load_jsonl(SRC / "relations.jsonl")
    evidence = load_jsonl(SRC / "evidence.jsonl")
    if not records:
        raise SystemExit(f"读不到出口记录：{SRC / 'records.jsonl'}")
    wanted = None if args.documents.strip() == "all" else \
        [x.strip() for x in args.documents.split(",") if x.strip()]
    docs = sorted({r["document_id"] for r in records})
    if wanted:
        miss = [d for d in wanted if d not in docs]
        if miss:
            raise SystemExit(f"出口里没有这些文献 {miss}；可选 {docs}")
        keep = set(wanted)
        records = [r for r in records if r["document_id"] in keep]
        relations = [x for x in relations if x["document_id"] in keep]
        evidence = [x for x in evidence if x["document_id"] in keep]

    entities, gaudit = build_entities(records)
    links = duplicate_candidate_links(entities)
    epistemic: list[dict] = []
    ir_texts = ir_element_texts()
    facts, fstats = build_facts(records, entities, relations, epistemic, ir_texts)
    projected, rstats = project_relations(relations, entities, facts)

    OUT.mkdir(parents=True, exist_ok=True)
    write_jsonl(OUT / "unified_entities.jsonl", entities)
    write_jsonl(OUT / "duplicate_candidate_links.jsonl", links)
    write_jsonl(OUT / "science_facts.jsonl", facts)
    write_jsonl(OUT / "epistemic_items.jsonl", epistemic)
    write_jsonl(OUT / "relation_projection.jsonl", projected)

    # ---- 覆盖率：每条原始记录必须恰好落在实体层或事实层一次
    ent_rows = [uid for e in entities for uid in e["member_record_row_uids"]]
    fact_rows = [uid for f in facts for uid in f["member_record_row_uids"]]
    all_rows = [r["row_uid"] for r in records]
    overlap = sorted(set(ent_rows) & set(fact_rows))
    accounted = set(ent_rows) | set(fact_rows)
    missing = sorted(set(all_rows) - accounted)
    dup_ent = [u for u, c in collections.Counter(ent_rows).items() if c > 1]
    dup_fact = [u for u, c in collections.Counter(fact_rows).items() if c > 1]

    # ---- 证据口径：原始引用 vs 去重后
    raw_anchor_mentions = sum(e["evidence_anchor_mentions"] for e in entities) \
        + sum(f["evidence_anchor_mentions"] for f in facts) + rstats["relations_raw"]
    distinct_entity_anchors = {(e["document_id"], a.get("element_id"), a.get("locator"))
                               for e in entities for a in e["evidence_anchors_distinct"]}
    distinct_fact_anchors = {(f["document_id"], a.get("element_id"), a.get("locator"))
                             for f in facts for a in f["evidence_anchors_distinct"]}
    ev_rows_distinct = {(x["row_uid"], x["element_id"], x.get("locator")) for x in evidence}

    # ---- 读盘复验：清单里的数字必须能从写出的文件重算出来
    re_ent = load_jsonl(OUT / "unified_entities.jsonl")
    ent_ids = {e["entity_id"] for e in re_ent}
    re_fact = load_jsonl(OUT / "science_facts.jsonl")
    re_links = load_jsonl(OUT / "duplicate_candidate_links.jsonl")
    re_proj = load_jsonl(OUT / "relation_projection.jsonl")
    counters = {
        "raw_extraction_records": len(records),
        "unified_science_entities": len(re_ent),
        "concrete_experiment_samples": sum(1 for e in re_ent if e["entity_layer"] == "SAMPLE"
                                           and e["specificity"] == "CONCRETE_SAMPLE"),
        "framework_type_entities": sum(1 for e in re_ent if e["specificity"] == "FRAMEWORK_TYPE"),
        "preparation_raw_material_entities": sum(1 for e in re_ent
                                                 if any(x.startswith("PREPARATION_RAW_MATERIAL")
                                                        for x in e["role_class"])),
        "external_literature_objects": sum(1 for e in re_ent if e["origin_class"] == "EXTERNAL_REFERENCE"),
        "merged_duplicate_entity_groups": sum(1 for e in re_ent
                                              if e["mapping_status"] == "MERGED_DUPLICATE_RECORDS"),
        "singleton_entities": sum(1 for e in re_ent if e["mapping_status"] == "SINGLETON"),
        "kept_separate_entities": sum(1 for e in re_ent
                                      if str(e["mapping_status"]).startswith("KEPT_SEPARATE")),
        "duplicate_candidate_links": len(re_links),
        "generic_label_entities": sum(1 for e in re_ent
                                      if e["mapping_status"] == "KEPT_SEPARATE_GENERIC_LABEL"),
        "independent_science_facts": len(re_fact),
        "facts_merged_from_duplicate_assertions": sum(1 for f in re_fact
                                                      if f["dedup_status"] == "MERGED_DUPLICATE_ASSERTIONS"),
        "facts_unanchored_to_entity": sum(1 for f in re_fact if f["anchor_status"] != "ANCHORED"),
        "facts_anchored_to_entity": sum(1 for f in re_fact if f["anchor_status"] == "ANCHORED"),
        "fact_anchor_method_rows": fstats["anchor_method_rows"],
        "ir_available_for_documents": sorted(ir_texts),
        "epistemic_items": len(load_jsonl(OUT / "epistemic_items.jsonl")),
        "relations_raw": len(re_proj),
        "relations_projected": sum(1 for x in re_proj if x["projection_status"] == "PROJECTED"),
        "relations_partial": sum(1 for x in re_proj if x["projection_status"] == "PARTIAL"),
        "relations_unresolved": sum(1 for x in re_proj if x["projection_status"] == "UNRESOLVED"),
        "distinct_projected_triples": rstats["projected_relation_triples"],
        "evidence_ledger_rows": len(evidence),
        "evidence_distinct_row_element_pairs": len(ev_rows_distinct),
        "distinct_evidence_anchors_on_entities": len(distinct_entity_anchors),
        "distinct_evidence_anchors_on_facts": len(distinct_fact_anchors),
        "raw_anchor_mentions_counted_before_dedup": raw_anchor_mentions,
    }

    self_checks = {
        "ruler_controls_all_pass": ctl["controls_all_pass"],
        "every_raw_record_accounted_exactly_once": (not missing and not overlap
                                                    and not dup_ent and not dup_fact
                                                    and len(all_rows) == len(accounted) + len(overlap)),
        "no_record_lost_between_exit_and_fusion": not missing,
        "no_record_double_counted_in_entity_and_fact_layers": not overlap,
        "manifest_counts_recompute_from_disk": (counters["raw_extraction_records"] == len(records)
                                                and counters["unified_science_entities"] == len(entities)
                                                and counters["independent_science_facts"] == len(facts)
                                                and counters["duplicate_candidate_links"] == len(links)),
        "every_entity_has_at_least_one_distinct_anchor_or_is_marked_unanchored":
            all(e["evidence_anchors_distinct"] for e in re_ent),
        "merged_groups_record_dedup_key": all(e["merge_basis"] for e in re_ent
                                              if e["mapping_status"] == "MERGED_DUPLICATE_RECORDS"),
        "duplicate_links_never_auto_merged": all(x["auto_merged"] is False for x in re_links),
        "no_generic_label_entity_was_merged":
            not [e for e in re_ent if e["mapping_status"] == "MERGED_DUPLICATE_RECORDS"
                 and GENERIC_LABEL_RE.match(norm_ws(e["surface_form"]))],
        "extraction_rounds_preserved": all(e["member_extraction_rounds"] for e in re_ent),
        "anchored_facts_point_to_existing_entities":
            all(f["entity_id"] in ent_ids for f in re_fact if f["anchor_status"] == "ANCHORED"),
        "every_unanchored_fact_carries_reason":
            all(f["anchor_status"].startswith("NOT_ANCHORED:") for f in re_fact
                if f["anchor_status"] != "ANCHORED"),
    }
    ok = all(self_checks.values())
    per_doc = {}
    for d in sorted({e["document_id"] for e in re_ent} | {f["document_id"] for f in re_fact}):
        fd = [f for f in re_fact if f["document_id"] == d]
        per_doc[d] = {
            "raw_records": sum(1 for r in records if r["document_id"] == d),
            "entities": sum(1 for e in re_ent if e["document_id"] == d),
            "concrete_samples": sum(1 for e in re_ent if e["document_id"] == d
                                    and e["entity_layer"] == "SAMPLE" and e["specificity"] == "CONCRETE_SAMPLE"),
            "merged_entity_groups": sum(1 for e in re_ent if e["document_id"] == d
                                        and e["mapping_status"] == "MERGED_DUPLICATE_RECORDS"),
            "duplicate_links": sum(1 for x in re_links if x["document_id"] == d),
            "facts": len(fd),
            "facts_anchored": sum(1 for f in fd if f["anchor_status"] == "ANCHORED"),
            "fact_non_anchor_reasons": dict(collections.Counter(
                f["anchor_status"].split(":", 1)[1] for f in fd if f["anchor_status"] != "ANCHORED")),
            "epistemic_items": sum(1 for x in epistemic if x["document_id"] == d),
            "relations": sum(1 for x in re_proj if x["document_id"] == d),
        }
    mcm = [e for e in re_ent if e["document_id"] == "DOC009" and e["normalized_surface_form"] == "mcm56"]
    manifest = {
        "unit": "P5-S02.6 FINAL T03 科学实体归一化与知识融合",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "llm_calls_made": 0,
        "source": {"final_knowledge": str(SRC),
                   "records_sha256": sha(SRC / "records.jsonl"),
                   "relations_sha256": sha(SRC / "relations.jsonl"),
                   "evidence_sha256": sha(SRC / "evidence.jsonl")},
        "entity_resolution_contract": {
            "dedup_key_fields": ["normalized_surface_form", "proposed_entity_type", "local_context",
                                 "source_document_id"],
            "merge_rule": "never_auto_merge; 本实现按身份维度全等才合并，其余保留为独立实体并给重复候选",
            "axes_used": ["source_document_id", "entity_layer", "specificity", "sample_state",
                          "origin_class", "normalized_surface_form"],
            "implemented": True,
        },
        "why_u12c_never_fused": {
            "root_cause": "U12c 出口按 record_identity()=(document, profile, chunk, record_id) 分组，"
                          "那是「记录身份」不是「实体身份」；同一实体的多轮抽取记录 id 不同，因此永远不重合。",
            "consequence": "MCM-56 在 DOC009 以 4 条记录出现，U12c 及后续表里仍是 4 行，实体层没有合并。",
            "evidence": {"mcm56_raw_rows": [x["row_uid"] for x in records if x["document_id"] == "DOC009"
                                            and surf_key(x.get("surface_form")) == "mcm56"
                                            and x["record_type"] == "CatalystSample"],
                         "u12c_output": str(SRC / "records.jsonl")},
            "this_unit": "在出口之上按身份维度重建实体层；不改动 final_knowledge，也不改 Schema。",
        },
        "counters": counters,
        "per_document": per_doc,
        "grouping_audit": gaudit,
        "fact_stats": fstats,
        "relation_stats": rstats,
        "mcm56_case": {"original_rows": [x["row_uid"] for x in records if x["document_id"] == "DOC009"
                                         and surf_key(x.get("surface_form")) == "mcm56"
                                         and x["record_type"] == "CatalystSample"],
                       "unified_entities": [{"entity_id": e["entity_id"], "members": e["member_record_ids"],
                                             "rounds": e["member_extraction_rounds"],
                                             "status": e["mapping_status"],
                                             "distinct_anchors": len(e["evidence_anchors_distinct"]),
                                             "facts_attributed": sum(1 for f in re_fact
                                                                     if f["entity_id"] == e["entity_id"])}
                                            for e in mcm]},
        "self_checks": self_checks,
        "controls": ctl,
        "result": "PASS" if ok else "FAIL",
        "coverage_gaps": {"missing_rows": missing[:20], "missing_count": len(missing),
                          "overlap_rows": overlap[:20],
                          "dup_in_entity_layer": dup_ent[:10], "dup_in_fact_layer": dup_fact[:10],
                          "unclassified_rows": gaudit["unclassified_rows"][:10],
                          "fact_host_row_methods": fstats["anchor_method_rows"],
                          "facts_not_anchored": counters["facts_unanchored_to_entity"],
                          "fact_anchor_rate": round(counters["facts_anchored_to_entity"]
                                                    / max(1, counters["independent_science_facts"]), 4),
                          "linkage_root_cause": "出口关系集只有 表征过程→特征、测量→数值 等链，"
                                                "没有把这些链接到样品实体上的端点（唯一 ABOUT_SAMPLE 的 object 为空），"
                                                "而证据锚点多为图注/表注级元素、本身不含样品名；"
                                                "修复位置在抽取的关系层，不在展示层。"},
        "output_dir": str(OUT),
    }
    (OUT / "fusion_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"result": manifest["result"], "self_checks": self_checks,
                      "counters": counters, "per_document": per_doc,
                      "mcm56_case": manifest["mcm56_case"],
                      "controls": ctl,
                      "coverage_gaps": manifest["coverage_gaps"],
                      "output_dir": str(OUT)}, ensure_ascii=False, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
