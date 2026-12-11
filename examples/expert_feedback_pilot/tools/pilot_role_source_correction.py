"""P5-S02.6 FINAL T04 —— 科学角色及来源修正（离线，0 次 LLM 调用）

修的是数据层分类，不是 HTML 标签。当前出口下游（tools/pilot_final_tables.py）按
「记录类型」和「关系谓语字面量」决定一条知识落在哪一栏：

    pilot_final_tables.py:444-446,473   CatalystComponent / HAS_COMPONENT → "活性组分"
    pilot_final_tables.py:612,640-649   PERF_TYPES 含 QuantityRecord → 所有数值记录进 "F_催化性能"

于是 PI 指出的三类错标在真实数据里成立：
    1) DOC009 的环己胺 / 硼酸 / 硅溶胶 / 铝酸钠 / NaOH 是制备原料，被当最终组成的活性组分；
    2) MWW 是骨架类型（材料类），不是某一批样品的活性组分；
    3) FU003 的 Ni/Pd 负载量是组成信息，被归入催化性能。

本模块给每条原始记录补三个数据层字段，供 T07/T08 直接消费，不再从 record_type 猜语义：
    component_role     —— 原料 / 载体 / 助剂 / 活性组分 / 骨架类型 / 未定（带原因）
    quantity_semantics —— 负载量 / 组成比 / 性能指标 / 反应条件 / 织构 / 结构 / 波谱 / 定义式 / 未定
    provenance_class   —— 本文自制结果 / 作者解释 / 外部引用 / 一般背景
每条判定都带回盘可核的逐字原文；证据不足写 UNDETERMINED:<原因>，不猜。

产物写入 output_s026/roles/。不改动 final_knowledge 与 entities 的任何输入文件，也不改 Schema。
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib
import re
from datetime import datetime, timezone

import pilot_entity_fusion as fusion

SRC = fusion.SRC
ENTDIR = fusion.OUT
OUT = pathlib.Path(os.environ.get("P5_T04_OUT_DIR") or fusion.CHAIN / "roles")
PREP = fusion.PREP

VALUE_TYPES = ("QuantityRecord", "Measurement", "PropertyObservation", "Observation")
COMPONENT_TYPES = ("CatalystComponent", "Support", "Promoter")
SAMPLE_TYPES = ("CatalystSample", "Catalyst")
PERFORMANCE_COLUMNS = {"性能指标", "稳定性", "动力学描述符"}

# ---------------------------------------------------------------- 语义分类词表

# 顺序即优先级：一条语句同时命中多类时取先命中者，全部命中如实记在 matched_kinds。
QUANTITY_KIND_RULES = [
    ("COMPOSITION_LOADING",
     r"\bloading\b|loaded\s+(?:at|to|with)|wt\s*%|mass\s*frac|content\s+of|amount\s+of\s+(?:ni|pd|pt|cu)"),
    ("COMPOSITION_RATIO",
     r"\bsi/?al\b|\bsi/?b\b|\bb/?al\b|\bsar\b|silica[-\s]to[-\s]alumina|al/(?:si|b)\b|"
     r"si\s*o\s*[2₂]\s*/\s*al\s*[2₂]\s*o\s*[3₃]|al\s*[2₂]\s*o\s*[3₃]\s*/\s*si\s*o\s*[2₂]"),
    ("DEFINITION_OR_EQUATION",
     r"=\s*(?:moles|mol)\b|defined\s+as|\bformula\b|\beq\.?\s*\d"),
    ("PROCESS_PARAMETER",
     r"space velocity|\bwhsv\b|\bw/f\b|feed\s+(?:ratio|molar)|contact\s+time|pretreat|\bmesh\b|"
     r"catalyst\s+amount|flow\s+rate|reaction\s+(?:time|temperature|pressure)"),
    ("PERFORMANCE_METRIC",
     r"conversion|selectivit|\byield\b|\btof\b|turnover|activity|productivity|fold\s+(?:in\s+tof|"
     r"increase|enhancement)"),
    ("PERFORMANCE_STABILITY",
     r"stabilit|on[-\s]?stream|deactivat|recycl|durabilit|regenerat"),
    ("KINETIC_DESCRIPTOR",
     r"activation\s+energy|apparent\s+activation|induction\s+period"),
    ("TEXTURAL_PROPERTY",
     r"surface\s+area|\bsbet\b|pore\s+(?:volume|size|diameter)|micropore|mesopore|external\s+surface|"
     r"\bvtotal\b|\bvmicro\b|\bvext\b|porosity"),
    ("STRUCTURAL_PROPERTY",
     r"crystallinit|crystal(?:lite)?\s+(?:size|domain)|layer\s+thickness|diffraction|\bxrd\b|framework|"
     r"interlayer|morpholog|particle\s+size|nanosheet"),
    ("SURFACE_CHEMISTRY_DESCRIPTOR",
     r"ni0/ni2|ni\s*0/ni\s*2|chemical\s+state|oxidation\s+state|surface\s+species|species\s+i|redox|\bni2\+"),
    ("SPECTROSCOPY_DESCRIPTOR",
     r"binding\s+energy|\bxps\b|\braman\b|\bppm\b|\bnmr\b|adsorption\s+band|ir\s+band|band\s+at"),
    ("THERMAL_PROPERTY",
     r"reduction\s+temperature|\bh2[-\s]tpd\b|\btpo\b|desorption\s+temperature|\btga\b|weight\s+loss|decompos"),
    ("ACIDITY_DESCRIPTOR",
     r"acidity|acid\s+site|br[oø]nsted|lewis|pyridine"),
]
KIND_TARGET = {   # 语义类 → (T07 目标表, 目标栏)
    "COMPOSITION_LOADING": ("C_实验事实知识", "组成/负载量"),
    "COMPOSITION_RATIO": ("C_实验事实知识", "组成比"),
    "PERFORMANCE_METRIC": ("C_实验事实知识", "性能指标"),
    "PERFORMANCE_STABILITY": ("C_实验事实知识", "稳定性"),
    "KINETIC_DESCRIPTOR": ("C_实验事实知识", "动力学描述符"),
    "TEXTURAL_PROPERTY": ("C_实验事实知识", "织构性质"),
    "STRUCTURAL_PROPERTY": ("C_实验事实知识", "结构/形貌"),
    "SURFACE_CHEMISTRY_DESCRIPTOR": ("C_实验事实知识", "表面化学态"),
    "SPECTROSCOPY_DESCRIPTOR": ("C_实验事实知识", "波谱归属"),
    "THERMAL_PROPERTY": ("C_实验事实知识", "热/还原性质"),
    "ACIDITY_DESCRIPTOR": ("C_实验事实知识", "酸性"),
    "PROCESS_PARAMETER": ("C_实验事实知识", "反应条件"),
    "DEFINITION_OR_EQUATION": ("D_认知型知识", "定义/计算式"),
}
UNDETERMINED_TARGET = ("H_未确定待专家裁定", "")

EXTERNAL_RE = re.compile(fusion.EXTERNAL_HINT, re.I)
INTERPRETATION_RE = re.compile(
    r"attribut|ascrib|suggest|indicat|impl(y|ies)|\bexplain|owing\s+to|due\s+to|is\s+caused\s+by|"
    r"result(?:s)?\s+from|we\s+propose|because\s+the|shows?\s+that|leads?\s+to\s+the|rather\s+than", re.I)
BACKGROUND_RE = re.compile(
    r"widely\s+(?:used|applied|studied)|in\s+recent\s+years|has\s+attracted|generally\s+(?:considered|accepted)|"
    r"it\s+is\s+known\s+that|are\s+regarded|remains\s+a\s+challenge|has\s+been\s+extensively", re.I)
OWN_MARKER_RE = re.compile(r"\bin\s+this\s+work\b|\bwe\s+(?:prepared|synthes|demonstr)|herein|"
                           r"catalyst\s+(?:was|were)\s+(?:prepared|synthesized)", re.I)
# 相互作用/效应类名称是概念，不是可称量的实体组分
CONCEPT_RE = re.compile(r"interaction|effect|synerg|spillover|mechanism|relationship|proximity|contact\s+between",
                        re.I)
NUM_RE = re.compile(r"\d+(?:\.\d+)?")

PROVENANCE_VOCAB = {"OWN_RESULT", "AUTHOR_INTERPRETATION", "EXTERNAL_CITATION", "GENERAL_BACKGROUND"}
COMPONENT_COLUMN = {"ACTIVE_COMPONENT": "活性组分", "SUPPORT": "载体", "PROMOTER": "助剂/改性",
                    "MATERIAL_CLASS_FRAMEWORK_TYPE": "骨架/材料类型",
                    "ACTIVE_COMPONENT_CANDIDATE": "待确认组分", "UNRESOLVED_COMPONENT_ROLE": "待专家裁定"}


# ---------------------------------------------------------------- 证据定位

def ir_raw_texts() -> dict[str, dict[str, str]]:
    """元素原文保留原始空白：逐字引文必须能按子串回盘核到。"""
    manifest = PREP / "preprocessing_manifest.json"
    if not manifest.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    for entry in json.loads(manifest.read_text(encoding="utf-8")).get("documents") or []:
        doc, rel = entry.get("document_id"), entry.get("document_ir")
        path = fusion.PILOT / str(rel or "")
        if not doc or not rel or not path.exists():
            continue
        ir = json.loads(path.read_text(encoding="utf-8"))
        out[doc] = {e["element_id"]: str(e.get("text") or "") for e in (ir.get("elements") or [])}
    return out


def needles(row: dict) -> list[str]:
    """定位钥匙：整条名称优先，取不到退化为数值 token（PDF 断词会让整条失配）。"""
    out = []
    for cand in (row.get("surface_form"), row.get("canonical_label")):
        key = fusion.surf_key(cand)
        if len(key) >= 6:
            out.append(key)
    for cand in (row.get("surface_form"), row.get("canonical_label")):
        for tok in NUM_RE.findall(str(cand or "")):
            if len(tok) >= 2:
                out.append(fusion.surf_key(tok))
    for cand in (row.get("surface_form"), row.get("canonical_label")):
        key = fusion.surf_key(cand)
        if 3 <= len(key) < 6:
            out.append(key)
    seen, ranked = set(), []
    for k in out:
        if k and k not in seen:
            seen.add(k)
            ranked.append(k)
    return ranked


def locate_evidence(row: dict, texts: dict) -> tuple[str, str, str]:
    """在记录自己引用的元素里找逐字原句；退到元素全文时只取前缀，保证仍是原文子串。"""
    anchors = [a.get("element_id") for a in (row.get("anchors") or []) if a.get("element_id")]
    doc_texts = texts.get(row["document_id"]) or {}
    cited = [(e, doc_texts[e]) for e in anchors if doc_texts.get(e)]
    if not cited:
        return "", ("NO_ANCHORS_ON_RECORD" if not anchors else "NO_IR_TEXT_FOR_ANCHORS"), ""
    for needle in needles(row):
        for eid, raw in cited:
            for sent in re.split(r"(?<=[.;])\s+", raw):
                if needle in fusion.surf_key(sent):
                    return sent, "VERBATIM_SENTENCE_IN_CITED_ELEMENT", eid
    eid, raw = cited[0]
    return raw[:400], "CITED_ELEMENT_TEXT_NO_SENTENCE_MATCH", eid


def quote_groundable(doc: str, quote: str, texts: dict) -> bool:
    return bool(quote) and any(quote in (raw or "") for raw in (texts.get(doc) or {}).values())


# ---------------------------------------------------------------- 三层判定

def matched_kinds(text: str) -> list[str]:
    low = str(text or "").lower()
    return [k for k, pat in QUANTITY_KIND_RULES if re.search(pat, low)]


# 量纲回退：记录里只有"数值+单位"、句子也没给性质名时才用；纯数字不回退。
UNIT_DIMENSION_FALLBACK = [
    (r"m\s*[2²]\s*/\s*g|m2\s*g", "TEXTURAL_PROPERTY"),
    (r"c\s*m\s*[3³]\s*/\s*g|cm3\s*g", "TEXTURAL_PROPERTY"),
    (r"\bev\b", "SPECTROSCOPY_DESCRIPTOR"),
    (r"c\s*m\s*[–—−-]\s*1|cm-1", "SPECTROSCOPY_DESCRIPTOR"),
]


def classify_quantity(row: dict, quote: str) -> dict:
    """数值/属性断言语义类：先读记录自己的名字与标签，再读逐字原句，最后才按量纲回退。"""
    blob = f"{row.get('surface_form')} {row.get('canonical_label')}".replace("_", " ")
    hits_label = matched_kinds(blob)
    hits_quote = matched_kinds(quote)
    hits = hits_label or hits_quote
    merged = sorted(set(hits_label + hits_quote))
    if not hits:
        unit = str(row.get("surface_form") or "").lower()
        for pat, kind in UNIT_DIMENSION_FALLBACK:
            if re.search(pat, unit):
                table, column = KIND_TARGET[kind]
                return {"kind": kind, "target": (table, column), "matched_kinds": [kind], "reason": None,
                        "kind_basis": "UNIT_DIMENSION_FALLBACK", "cross_kind_conflict": False}
        return {"kind": "UNDETERMINED_QUANTITY_KIND", "target": UNDETERMINED_TARGET, "matched_kinds": [],
                "reason": "NO_KIND_KEYWORD_AND_NO_UNIT", "kind_basis": None, "cross_kind_conflict": False}
    table, column = KIND_TARGET[hits[0]]
    return {"kind": hits[0], "target": (table, column), "matched_kinds": merged, "kind_basis": "TEXT_KEYWORD",
            "reason": None,
            "cross_kind_conflict": len(merged) > 1 and len({KIND_TARGET[k][1] for k in merged}) > 1}


def edge_context(row: dict, edges: list[dict]) -> dict:
    """组分是否出现在样品自己的命名里 —— 判活性组分看证据，不看谓语字面量。"""
    sk = fusion.surf_key(row.get("surface_form") or row.get("canonical_label"))
    named_in, linked = False, []
    for rel in edges:
        if rel.get("predicate") not in ("HAS_COMPONENT", "SUPPORTED_ON", "MODIFIED_BY"):
            continue
        other = (rel.get("object_surface") if rel.get("subject_row_uid") == row["row_uid"]
                 else rel.get("subject_surface"))
        osk = fusion.surf_key(other)
        if other and sk and len(sk) >= 2 and sk in osk:
            named_in = True
            linked.append(str(other))
    return {"named_in_sample_label": named_in, "linked_sample_labels": sorted(set(linked))[:4]}


def classify_component(row: dict, quote: str, edges: list[dict]) -> dict:
    """原料 / 骨架类型 / 活性组分分开：HAS_COMPONENT 谓语不等于活性组分。"""
    base = fusion.detect_role(row["record_type"], fusion.text_of(row), "COMPONENT")
    sk = fusion.surf_key(row.get("surface_form") or row.get("canonical_label"))
    ctx = edge_context(row, edges)
    name = fusion.norm_ws(f"{row.get('surface_form')} {row.get('canonical_label')}")
    if CONCEPT_RE.search(name):
        return {"component_role": "CONCEPT_NOT_COMPONENT", "column": "概念/机理（非实体组分）",
                "role_reason": "名称指的是一种相互作用/效应概念，不是可称量的实体组分，不能进组成表当载体或活性组分",
                "is_active_component_claim": False, "is_final_composition_claim": False,
                "named_in_sample_label": ctx["named_in_sample_label"],
                "linked_sample_labels": ctx["linked_sample_labels"], "raw_material_kind": None}
    if base.startswith("PREPARATION_RAW_MATERIAL"):
        role = base
        why = ("名称是制备原料/溶剂/模板剂/气氛：文献把它写在制备步骤里，"
               "没有证据表明它作为组分留在最终样品中，故不映射为活性组分或最终组成")
    elif sk in fusion.FRAMEWORK_CODES:
        role = "MATERIAL_CLASS_FRAMEWORK_TYPE"
        why = "名称是骨架类型（IZA 骨架代码/材料类），描述结构类别而非某一批样品的活性组分"
    elif base == "SUPPORT":
        role, why = "SUPPORT", "记录类型或名称指明是载体"
    elif base == "PROMOTER":
        role, why = "PROMOTER", "记录类型或名称指明是助剂/改性组分"
    elif base == "ACTIVE_METAL_CANDIDATE":
        if ctx["named_in_sample_label"]:
            role, why = "ACTIVE_COMPONENT", "元素名出现在本文样品的命名（化学式标签）里，是本文最终样品的组分"
        else:
            role, why = "ACTIVE_COMPONENT_CANDIDATE", "金属名未在本文样品命名中出现，待专家确认是否为最终组分"
    else:
        role, why = "UNRESOLVED_COMPONENT_ROLE", "记录名与证据原文都不足以确定它在最终样品中的角色"
    return {"component_role": role, "role_reason": why,
            "column": COMPONENT_COLUMN.get(role, "原料（非最终组成）" if role.startswith("PREPARATION_RAW_MATERIAL")
                                           else "待专家裁定"),
            "is_active_component_claim": role == "ACTIVE_COMPONENT",
            "is_final_composition_claim": role in ("ACTIVE_COMPONENT", "SUPPORT", "PROMOTER"),
            "named_in_sample_label": ctx["named_in_sample_label"],
            "linked_sample_labels": ctx["linked_sample_labels"],
            "raw_material_kind": role.split(":", 1)[1] if ":" in role else None}


def classify_sample(row: dict, quote: str) -> dict:
    blob = f"{fusion.text_of(row)} {quote}"
    if str(row.get("origin")) == "EXTERNAL_REFERENCE" or EXTERNAL_RE.search(blob):
        role, why = "EXTERNAL_LITERATURE_REF", "origin=EXTERNAL_REFERENCE 或证据原文含引用标记"
    elif re.search(fusion.CONTROL_TOKENS, blob, re.I):
        role, why = "CONTROL_OR_BENCHMARK", "证据原文含对照/商用/空白标记"
    else:
        role, why = "OWN_SAMPLE", "本文自制样品：origin 与证据原文均无外部来源标记"
    return {"sample_role": role, "role_reason": why,
            "column": {"OWN_SAMPLE": "本文样品", "CONTROL_OR_BENCHMARK": "对照/商用样",
                       "EXTERNAL_LITERATURE_REF": "外部文献对象"}[role]}


def classify_provenance(row: dict, quote: str, method: str, kind: str | None) -> dict:
    """本文自制结果 / 作者解释 / 外部引用 / 一般背景 四类严格分开，各带证据。

    证据只退到段落级（CITED_ELEMENT_TEXT_NO_SENTENCE_MATCH）时给 ELEMENT_LEVEL 置信度：
    段落里出现过这段话，不等于这段话就是本文样品的结果。
    """
    confidence = "SENTENCE_LEVEL" if method == "VERBATIM_SENTENCE_IN_CITED_ELEMENT" else "ELEMENT_LEVEL"

    def out(cls, basis=None):
        return {"provenance_class": cls, "provenance_basis": basis, "provenance_confidence": confidence}

    if not quote:
        return out("UNDETERMINED:" + method)
    if str(row.get("origin")) == "EXTERNAL_REFERENCE":
        return out("EXTERNAL_CITATION", "EXIT_ORIGIN_FIELD_EXTERNAL_REFERENCE")
    if row["record_type"] == "Claim":
        return out("AUTHOR_INTERPRETATION", "RECORD_TYPE_CLAIM")
    if INTERPRETATION_RE.search(quote):
        if BACKGROUND_RE.search(quote):
            return out("GENERAL_BACKGROUND", "BACKGROUND_MARKER_IN_CITED_TEXT")
        return out("AUTHOR_INTERPRETATION", "INTERPRETATION_MARKER_IN_CITED_TEXT")
    if kind == "DEFINITION_OR_EQUATION":
        return out("GENERAL_BACKGROUND", "DEFINITION_OR_EQUATION")
    if BACKGROUND_RE.search(quote):
        return out("GENERAL_BACKGROUND", "BACKGROUND_MARKER_IN_CITED_TEXT")
    if EXTERNAL_RE.search(quote) and not OWN_MARKER_RE.search(quote):
        return out("EXTERNAL_CITATION", "CITATION_MARKER_IN_CITED_TEXT")
    if row["record_type"] in VALUE_TYPES + SAMPLE_TYPES + COMPONENT_TYPES + (
            "PreparationProcess", "CharacterizationProcess", "CharacterizationFeature", "ConditionSet",
            "PerformanceTest", "Evidence"):
        return out("OWN_RESULT", "EXIT_ORIGIN_FIELD_DIRECT_OBSERVATION"
                   if row.get("origin") == "DIRECT_OBSERVATION" else "AUTHOR_STATED_WITH_VERBATIM_EVIDENCE")
    return out("UNDETERMINED:NO_PROVENANCE_MARKER")


# ---------------------------------------------------------------- 改前口径（缺陷定位用）

def exit_section_now(row: dict) -> str:
    """复算 pilot_final_tables.py 的现行落栏口径，用来证明"改前是什么"。"""
    rt = row["record_type"]
    if rt in COMPONENT_TYPES:
        return "出口B_催化剂组成:活性组分列"
    if rt in VALUE_TYPES:
        return "出口F_催化性能"
    if rt == "ConditionSet":
        return "出口E_反应条件"
    if rt in ("Claim", "Evidence"):
        return "出口I_作者解释与证据陈述"
    if rt in SAMPLE_TYPES:
        return "出口B_催化剂组成:样品行"
    return "出口C/D_方法与表征"


# 现行出口栏 → T07 新表（§8 的 A–F 方案），只用于判断"改前后是否换表"
EXIT_TABLE_NOW = {"出口F_催化性能": "C_实验事实知识", "出口E_反应条件": "C_实验事实知识",
                  "出口B_催化剂组成:活性组分列": "B_统一实体", "出口B_催化剂组成:样品行": "B_统一实体",
                  "出口I_作者解释与证据陈述": "D_认知型知识", "出口C/D_方法与表征": "C_实验事实知识"}


def defect_class(row: dict, before: str, table: str, column: str, comp: dict | None) -> str | None:
    if comp and comp["component_role"].startswith("PREPARATION_RAW_MATERIAL"):
        return "RAW_MATERIAL_MAPPED_AS_ACTIVE_COMPONENT"
    if comp and comp["component_role"] == "MATERIAL_CLASS_FRAMEWORK_TYPE":
        return "FRAMEWORK_TYPE_MAPPED_AS_ACTIVE_COMPONENT"
    if before == "出口F_催化性能":
        if column in ("组成/负载量", "组成比"):
            return "COMPOSITION_LOADING_MAPPED_AS_PERFORMANCE"
        if column == "反应条件":
            return "PROCESS_PARAMETER_MAPPED_AS_PERFORMANCE"
        if column in ("织构性质", "结构/形貌", "波谱归属", "表面化学态", "热/还原性质", "酸性"):
            return "CHARACTERIZATION_PROPERTY_MAPPED_AS_PERFORMANCE"
        if table == "D_认知型知识":
            return "DEFINITION_MAPPED_AS_MEASURED_VALUE"
        if table == "H_未确定待专家裁定":
            return "PERFORMANCE_COLUMN_CONTAINS_UNKINDLED_VALUE"
    return None


# ---------------------------------------------------------------- 主流程

def load_jsonl(p: pathlib.Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def write_jsonl(p: pathlib.Path, rows: list[dict]) -> None:
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


NON_VALUE_COLUMNS = {"PreparationProcess": ("C_实验事实知识", "制备方法/步骤"),
                     "CharacterizationProcess": ("C_实验事实知识", "表征方法"),
                     "CharacterizationFeature": ("C_实验事实知识", "表征特征"),
                     "ConditionSet": ("C_实验事实知识", "反应条件"),
                     "PerformanceTest": ("C_实验事实知识", "性能测试条目")}
EPISTEMIC_COLUMNS = {"Claim": ("D_认知型知识", "作者论断/解释"),
                     "Evidence": ("D_认知型知识", "证据陈述")}


def annotate_all(records, relations, entities, texts):
    uid2ent = {uid: e["entity_id"] for e in entities for uid in e["member_record_row_uids"]}
    edges_by_uid = collections.defaultdict(list)
    for rel in relations:
        for uid in (rel.get("subject_row_uid"), rel.get("object_row_uid")):
            if uid:
                edges_by_uid[uid].append(rel)

    roles, corrections, comp_split, prov = [], [], [], []
    for row in records:
        rt = row["record_type"]
        quote, method, eid = locate_evidence(row, texts)
        comp = sam = q = None
        if rt in VALUE_TYPES:
            q = classify_quantity(row, quote)
            table, column = q["target"]
        elif rt in COMPONENT_TYPES:
            comp = classify_component(row, quote, edges_by_uid.get(row["row_uid"], []))
            table = "D_认知型知识" if comp["component_role"] == "CONCEPT_NOT_COMPONENT" else "B_统一实体"
            column = comp["column"]
        elif rt in SAMPLE_TYPES:
            sam = classify_sample(row, quote)
            table, column = "B_统一实体", sam["column"]
        elif rt in NON_VALUE_COLUMNS:
            table, column = NON_VALUE_COLUMNS[rt]
        elif rt in EPISTEMIC_COLUMNS:
            table, column = EPISTEMIC_COLUMNS[rt]
        else:
            table, column = UNDETERMINED_TARGET
        p = classify_provenance(row, quote, method, q and q["kind"])
        before = exit_section_now(row)
        roles.append({
            "document_id": row["document_id"], "row_uid": row["row_uid"], "record_id": row["record_id"],
            "record_type": rt, "entity_id": uid2ent.get(row["row_uid"]),
            "surface_form": row.get("surface_form"), "canonical_label": row.get("canonical_label"),
            "exit_section_before": before, "target_table": table, "target_column": column,
            "quantity_semantics": q and q["kind"], "component_role": comp and comp["component_role"],
            "sample_role": sam and sam["sample_role"],
            "role_reason": (comp or sam or {}).get("role_reason"),
            "matched_kinds": q["matched_kinds"] if q else [],
            "kind_basis": q["kind_basis"] if q else None,
            "cross_kind_conflict": bool(q and q["cross_kind_conflict"]),
            "undetermined_reason": q["reason"] if q else None,
            "provenance_class": p["provenance_class"], "provenance_basis": p["provenance_basis"],
            "provenance_confidence": p["provenance_confidence"],
            "evidence_method": method, "evidence_element_id": eid, "evidence_quote": quote,
            "evidence_groundable": quote_groundable(row["document_id"], quote, texts),
        })
        defect = defect_class(row, before, table, column, comp)
        moved_table = EXIT_TABLE_NOW.get(before, "") != table
        misplaced_column = (before == "出口F_催化性能" and column not in PERFORMANCE_COLUMNS) or \
            (before.endswith(":活性组分列") and comp is not None and not comp["is_active_component_claim"])
        if defect or moved_table or misplaced_column:
            corrections.append({
                "document_id": row["document_id"], "row_uid": row["row_uid"], "record_id": row["record_id"],
                "entity_id": uid2ent.get(row["row_uid"]), "record_type": rt,
                "surface_form": row.get("surface_form"), "canonical_label": row.get("canonical_label"),
                "defect_class": defect or "SECTION_REASSIGNED_BY_SEMANTIC_ROLE",
                "before_label": before, "after_label": f"{table}:{column}",
                "component_role": comp and comp["component_role"],
                "raw_material_kind": comp and comp.get("raw_material_kind"),
                "quantity_semantics": q and q["kind"], "provenance_class": p["provenance_class"],
                "provenance_confidence": p["provenance_confidence"],
                "why": (comp or {}).get("role_reason") or "按逐字证据的语义类重排分栏，不再由 record_type 决定",
                "evidence_method": method, "evidence_element_id": eid, "evidence_quote": quote,
                "evidence_groundable": quote_groundable(row["document_id"], quote, texts),
            })
        if comp:
            for rel in edges_by_uid.get(row["row_uid"], []):
                pred = rel.get("predicate")
                if pred not in ("HAS_COMPONENT", "SUPPORTED_ON", "MODIFIED_BY"):
                    continue
                mapped_active = pred == "HAS_COMPONENT"
                comp_split.append({
                    "document_id": row["document_id"], "relation_id": rel.get("relation_id"),
                    "predicate": pred, "subject_surface": rel.get("subject_surface"),
                    "object_surface": rel.get("object_surface"),
                    "component_record_id": row["record_id"],
                    "component_entity_id": uid2ent.get(row["row_uid"]),
                    "component_role": comp["component_role"],
                    "exit_column_now": ("活性组分" if mapped_active else
                                        "载体" if pred == "SUPPORTED_ON" else "助剂/改性"),
                    "correct_column": comp["column"],
                    "mapped_as_active_component_now": mapped_active,
                    "should_map_as_active_component": comp["is_active_component_claim"],
                    "over_mapped": mapped_active and not comp["is_active_component_claim"],
                    "blocking_evidence": comp["role_reason"],
                    "subject_is_generic_label": bool(fusion.GENERIC_LABEL_RE.match(
                        fusion.norm_ws(rel.get("subject_surface") or ""))),
                    "evidence_quote": quote, "evidence_element_id": eid,
                })
        prov.append({"document_id": row["document_id"], "row_uid": row["row_uid"],
                     "record_id": row["record_id"], "record_type": rt,
                     "entity_id": uid2ent.get(row["row_uid"]), "surface_form": row.get("surface_form"),
                     "canonical_label": row.get("canonical_label"),
                     "provenance_class": p["provenance_class"], "provenance_basis": p["provenance_basis"],
                     "provenance_confidence": p["provenance_confidence"],
                     "quantity_semantics": q and q["kind"], "target_table": table,
                     "target_column": column, "evidence_method": method,
                     "evidence_element_id": eid, "evidence_quote": quote})
    return roles, corrections, comp_split, prov


# ---------------------------------------------------------------- 尺子对照（正/负成对）

def controls() -> dict:
    """每条判据配一对：注入的缺陷必须被抓住，合法样本不得被误伤。"""
    tx = {"CTL": {
        "X_p1_e1": "Boric acid and cyclohexylamine were used as reagents, and the mixture was heated at 160 °C.",
        "X_p1_e2": "Pd loading of approximately 0.2 wt % was measured by ICP-OES over CeO2.",
        "X_p1_e3": "The catalyst gave 45.9% FA conversion with 100% selectivity to THFA.",
        "X_p1_e4": "TOF = moles of a generated product / moles of Ni × time.",
        "X_p1_e5": "Cyclohexene was introduced with a weight hourly space velocity (WHSV) of 2 h−1.",
        "X_p1_e6": "The improved stability is attributed to the intimate Ni-Pd contact.",
        "X_p1_e7": "Zeolite beta has been extensively studied as an acidic material.",
        "X_p1_e8": "The dealuminated material was prepared as previously reported (Ref. 21).",
        "X_p1_e9": "The Si/Al molar ratio of the final solid was 51.3."}}

    def rec(rt, sf, cl, eid, origin="AUTHOR_STATED"):
        return {"document_id": "CTL", "row_uid": f"CTL|p|1|{sf}", "record_id": f"CTL-{sf}",
                "record_type": rt, "surface_form": sf, "canonical_label": cl, "origin": origin,
                "fields": {}, "anchors": [{"element_id": eid, "locator": "page:1/" + eid}]}

    checks = []

    def chk(name, kind, ok, detail=""):
        checks.append({"id": name, "type": kind, "pass": bool(ok), "detail": str(detail)[:120]})

    edges = [{"predicate": "HAS_COMPONENT", "subject_row_uid": "S1", "subject_surface": "Ni-Pd/CeO2",
              "object_row_uid": "CTL|p|1|Pd", "object_surface": "Pd", "relation_id": "E1"},
             {"predicate": "HAS_COMPONENT", "subject_row_uid": "S1", "subject_surface": "Ni-Pd/CeO2",
              "object_row_uid": "CTL|p|1|boric acid", "object_surface": "boric acid", "relation_id": "E2"}]
    boric = classify_component(rec("CatalystComponent", "boric acid", "boric acid", "X_p1_e1"),
                               tx["CTL"]["X_p1_e1"], [])
    chk("raw_material_not_active_component", "POSITIVE",
        boric["component_role"].startswith("PREPARATION_RAW_MATERIAL")
        and not boric["is_active_component_claim"] and boric["column"].startswith("原料"), boric["component_role"])
    pd = classify_component(rec("CatalystComponent", "Pd", "Pd", "X_p1_e2"), tx["CTL"]["X_p1_e2"], edges)
    chk("metal_named_in_sample_label_stays_active", "NEGATIVE",
        pd["component_role"] == "ACTIVE_COMPONENT" and pd["is_active_component_claim"], pd["component_role"])

    mww = classify_component(rec("CatalystComponent", "MWW", "MWW framework type", "X_p1_e1"), "", [])
    chk("framework_type_not_active_component", "POSITIVE",
        mww["component_role"] == "MATERIAL_CLASS_FRAMEWORK_TYPE" and mww["column"] == "骨架/材料类型",
        mww["component_role"])
    m56 = classify_sample(rec("CatalystSample", "MCM-56", "MCM-56", "X_p1_e3"), tx["CTL"]["X_p1_e3"])
    chk("own_sample_not_flagged_as_framework_error", "NEGATIVE",
        m56["sample_role"] == "OWN_SAMPLE" and m56["column"] == "本文样品", m56["sample_role"])

    load = classify_quantity(rec("QuantityRecord", "Ni loadings of approximately 10 wt %", "loading", "X_p1_e2"),
                             tx["CTL"]["X_p1_e2"])
    chk("loading_lands_on_composition_column", "POSITIVE",
        load["kind"] == "COMPOSITION_LOADING" and load["target"][1] == "组成/负载量", load["target"])
    conv = classify_quantity(rec("QuantityRecord", "45.9% conversion", "FA conversion", "X_p1_e3"),
                             tx["CTL"]["X_p1_e3"])
    chk("genuine_metric_stays_in_performance_column", "NEGATIVE",
        conv["kind"] == "PERFORMANCE_METRIC" and conv["target"][1] == "性能指标", conv["target"])

    tof_def = classify_quantity(rec("QuantityRecord",
                                    "TOF = moles of a generated product / moles of Ni × time",
                                    "TOF definition", "X_p1_e4"), tx["CTL"]["X_p1_e4"])
    chk("definition_is_not_measured_value", "POSITIVE",
        tof_def["kind"] == "DEFINITION_OR_EQUATION" and tof_def["target"][0] == "D_认知型知识", tof_def["target"])
    tof_val = classify_quantity(rec("QuantityRecord", "211.6 h–1", "TOF for FFA hydrogenation", "X_p1_e3"),
                                "The Ni-Pd/CeO2 gave a TOF of 211.6 h−1 for FFA hydrogenation.")
    chk("unit_bearing_tof_is_a_metric", "NEGATIVE", tof_val["kind"] == "PERFORMANCE_METRIC", tof_val["kind"])

    whsv = classify_quantity(rec("QuantityRecord", "weight hourly space velocity (WHSV) of 2 h−1",
                                 "Cyclohexene WHSV = 2 h−1", "X_p1_e5"), tx["CTL"]["X_p1_e5"])
    chk("space_velocity_is_condition", "POSITIVE", whsv["kind"] == "PROCESS_PARAMETER", whsv["kind"])
    tex = classify_quantity(rec("QuantityRecord", "483 m2 g−1", "SBET value", "X_p1_e1"),
                            "The sample had an SBET of 483 m2 g−1.")
    chk("textural_property_not_performance", "POSITIVE", tex["target"][1] == "织构性质", tex["target"])

    sar = classify_quantity(rec("QuantityRecord", "SiO2/Al2O3 molar ratio of 51.3", "SiO2/Al2O3", "X_p1_e9"),
                            tx["CTL"]["X_p1_e9"])
    sar_oxide = classify_quantity(rec("Measurement", "SiO2/Al2O3", "SiO2/Al2O3", "X_p1_e1"), "Sample")
    chk("final_composition_ratio_not_dropped_as_raw_material", "NEGATIVE",
        sar["kind"] == "COMPOSITION_RATIO" and sar["target"][1] == "组成比"
        and sar_oxide["kind"] == "COMPOSITION_RATIO", (sar["kind"], sar_oxide["kind"]))

    interp = classify_provenance(rec("Observation", "the latter has more surface area", "surface area", "X_p1_e6"),
                                 tx["CTL"]["X_p1_e6"], "VERBATIM_SENTENCE_IN_CITED_ELEMENT", None)
    chk("author_interpretation_split_out", "POSITIVE",
        interp["provenance_class"] == "AUTHOR_INTERPRETATION", interp["provenance_class"])
    own = classify_provenance(rec("QuantityRecord", "100% cyclohexene conversion after 200 h on stream",
                                  "conversion", "X_p1_e3"), tx["CTL"]["X_p1_e3"],
                              "VERBATIM_SENTENCE_IN_CITED_ELEMENT", "PERFORMANCE_METRIC")
    chk("own_result_not_treated_as_interpretation", "NEGATIVE",
        own["provenance_class"] == "OWN_RESULT", own["provenance_class"])

    ext = classify_provenance(rec("CatalystSample", "dealuminated material", "material", "X_p1_e8",
                                  origin="EXTERNAL_REFERENCE"), tx["CTL"]["X_p1_e8"],
                              "VERBATIM_SENTENCE_IN_CITED_ELEMENT", None)
    chk("external_citation_detected", "POSITIVE", ext["provenance_class"] == "EXTERNAL_CITATION",
        ext["provenance_class"])
    back = classify_provenance(rec("PropertyObservation", "widely studied zeolite beta", "background", "X_p1_e7"),
                               tx["CTL"]["X_p1_e7"], "VERBATIM_SENTENCE_IN_CITED_ELEMENT", None)
    chk("general_background_detected", "POSITIVE", back["provenance_class"] == "GENERAL_BACKGROUND",
        back["provenance_class"])

    nog = classify_provenance(rec("QuantityRecord", "51.3", "51.3", "GHOST_e9"), "",
                              "NO_IR_TEXT_FOR_ANCHORS", None)
    chk("no_evidence_never_invents_class", "POSITIVE",
        nog["provenance_class"].startswith("UNDETERMINED:"), nog["provenance_class"])
    unk = classify_quantity(rec("QuantityRecord", "0.68", "0.68", "X_p1_e1"),
                            "The gel was stirred for 30 min.")
    chk("value_without_semantic_marker_stays_undetermined", "POSITIVE",
        unk["kind"] == "UNDETERMINED_QUANTITY_KIND" and unk["target"] == UNDETERMINED_TARGET
        and unk["reason"] == "NO_KIND_KEYWORD_AND_NO_UNIT", unk["kind"])
    unit_fallback = classify_quantity(rec("QuantityRecord", "483 m2 g−1", "483 m2 g−1", "X_p1_e1"),
                                      "The values are listed in Table 2.")
    chk("specific_area_unit_falls_back_to_textural", "NEGATIVE",
        unit_fallback["kind"] == "TEXTURAL_PROPERTY"
        and unit_fallback["kind_basis"] == "UNIT_DIMENSION_FALLBACK"
        and unit_fallback["target"][1] == "织构性质", unit_fallback)
    smsi = classify_component(rec("Support", "Strong Metal-Support Interaction",
                                  "metal-support interaction", "X_p1_e6"), tx["CTL"]["X_p1_e6"], [])
    chk("interaction_concept_not_an_entity_component", "POSITIVE",
        smsi["component_role"] == "CONCEPT_NOT_COMPONENT" and not smsi["is_final_composition_claim"],
        smsi["component_role"])
    ceria = classify_component(rec("Support", "ceria support", "CeO2", "X_p1_e2"), "", [])
    chk("named_support_stays_support", "NEGATIVE",
        ceria["component_role"] == "SUPPORT" and ceria["column"] == "载体", ceria["component_role"])

    feat = classify_provenance(rec("CharacterizationFeature", "11B MAS NMR", "11B MAS NMR", "X_p1_e1"),
                               "1D 11B MAS NMR spectra were recorded using a 4 mm probe.",
                               "VERBATIM_SENTENCE_IN_CITED_ELEMENT", None)
    chk("own_characterization_feature_not_left_undetermined", "NEGATIVE",
        feat["provenance_class"] == "OWN_RESULT", feat["provenance_class"])
    causal = classify_provenance(rec("Evidence", "experiments show the real origin of the activity", "证据",
                                     "X_p1_e6"),
                                 "Both these experiments show that it may not be the alkalinity but rather the "
                                 "presence of boron that leads to the improved stability.",
                                 "VERBATIM_SENTENCE_IN_CITED_ELEMENT", None)
    chk("causal_evidence_statement_is_interpretation_not_own_value", "POSITIVE",
        causal["provenance_class"] == "AUTHOR_INTERPRETATION", causal["provenance_class"])

    chk("fabricated_quote_fails_grounding", "POSITIVE",
        not quote_groundable("CTL", "Boric acid was the active component of the catalyst.", tx))
    chk("verbatim_quote_grounds", "NEGATIVE", quote_groundable("CTL", tx["CTL"]["X_p1_e2"], tx))

    g = classify_component(rec("CatalystComponent", "Pd", "Pd", "X_p1_e2"), "",
                           [{"predicate": "MODIFIED_BY", "subject_row_uid": "S9",
                             "subject_surface": "spent catalyst",
                             "object_row_uid": "CTL|p|1|Pd", "object_surface": "Pd", "relation_id": "E9"}])
    chk("generic_subject_gives_no_component_evidence", "POSITIVE",
        fusion.GENERIC_LABEL_RE.match("spent catalyst") is not None
        and not g["named_in_sample_label"] and g["component_role"] == "ACTIVE_COMPONENT_CANDIDATE",
        g["component_role"])
    chk("named_subject_gives_component_evidence", "NEGATIVE",
        pd["named_in_sample_label"] and pd["linked_sample_labels"] == ["Ni-Pd/CeO2"], pd["linked_sample_labels"])

    ok = all(c["pass"] for c in checks)
    return {"controls_all_pass": ok,
            "positive_controls": sum(1 for c in checks if c["type"] == "POSITIVE"),
            "negative_controls": sum(1 for c in checks if c["type"] == "NEGATIVE"),
            "checks": checks, "failed": [c for c in checks if not c["pass"]]}


# ---------------------------------------------------------------- 出口

PI_NAMED_ITEMS = [("DOC009", "cyclohexylamine"), ("DOC009", "boric acid"), ("DOC009", "silica sol"),
                  ("DOC009", "sodium aluminate"), ("DOC009", "sodium hydroxide"), ("DOC009", "mww"),
                  ("FU003", "Ni loadings of approximately 10 wt %"),
                  ("FU003", "Pd loading of approximately 0.2 wt %"),
                  ("FU003", "Pd loadings varying from 0.05 to 1.0 wt %")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--documents", default="DOC009,FU003,FU001-SI1", help="逗号分隔；all 表示出口里的全部文献")
    args = ap.parse_args()

    ctl = controls()
    if not ctl["controls_all_pass"]:
        print(json.dumps({"result": "FAIL", "reason": "尺子自检未过", "failed": ctl["failed"]},
                         ensure_ascii=False, indent=1))
        return 1

    input_files = (SRC / "records.jsonl", SRC / "relations.jsonl", SRC / "evidence.jsonl")
    input_sha = {p.name: fusion.sha(p) for p in input_files}
    records, relations = load_jsonl(SRC / "records.jsonl"), load_jsonl(SRC / "relations.jsonl")
    entities = load_jsonl(ENTDIR / "unified_entities.jsonl")
    if not records:
        raise SystemExit(f"读不到出口记录：{SRC / 'records.jsonl'}")
    if not entities:
        raise SystemExit(f"读不到 T03 实体层：{ENTDIR / 'unified_entities.jsonl'}；请先运行 pilot_entity_fusion.py")
    docs = sorted({r["document_id"] for r in records})
    wanted = None if args.documents.strip() == "all" else \
        [x.strip() for x in args.documents.split(",") if x.strip()]
    if wanted:
        miss = [d for d in wanted if d not in docs]
        if miss:
            raise SystemExit(f"出口里没有这些文献 {miss}；可选 {docs}")
        keep = set(wanted)
        records = [r for r in records if r["document_id"] in keep]
        relations = [x for x in relations if x["document_id"] in keep]
        entities = [e for e in entities if e["document_id"] in keep]
    texts = ir_raw_texts()
    roles, corrections, comp_split, prov = annotate_all(records, relations, entities, texts)

    OUT.mkdir(parents=True, exist_ok=True)
    write_jsonl(OUT / "record_roles.jsonl", roles)
    write_jsonl(OUT / "role_corrections.jsonl", corrections)
    write_jsonl(OUT / "component_role_split.jsonl", comp_split)
    write_jsonl(OUT / "provenance_split.jsonl", prov)

    # ---- 读盘复验：清单里的每个数字都从写出的文件重算
    re_roles = load_jsonl(OUT / "record_roles.jsonl")
    re_corr = load_jsonl(OUT / "role_corrections.jsonl")
    re_comp = load_jsonl(OUT / "component_role_split.jsonl")
    re_prov = load_jsonl(OUT / "provenance_split.jsonl")
    unkind = [r for r in re_roles if r["quantity_semantics"] == "UNDETERMINED_QUANTITY_KIND"]
    loading_in_perf = [r for r in re_roles if r["target_column"] in PERFORMANCE_COLUMNS
                       and r["quantity_semantics"] in ("COMPOSITION_LOADING", "COMPOSITION_RATIO")]
    metric_rows = [r for r in re_roles if r["target_column"] in PERFORMANCE_COLUMNS]
    raw_as_active = [x for x in re_comp if x["component_role"].startswith("PREPARATION_RAW_MATERIAL")
                     and x["should_map_as_active_component"]]
    fw_as_active = [x for x in re_comp if x["component_role"] == "MATERIAL_CLASS_FRAMEWORK_TYPE"
                    and x["should_map_as_active_component"]]
    over_mapped = [x for x in re_comp if x["over_mapped"]]
    bad_prov = [r for r in re_prov if r["provenance_class"] not in PROVENANCE_VOCAB
                and not r["provenance_class"].startswith("UNDETERMINED:")]
    ungrounded = [r for r in re_roles if r["evidence_quote"] and not r["evidence_groundable"]]
    corr_ungrounded = [x for x in re_corr if not x["evidence_groundable"]]
    sk_of = lambda s: fusion.surf_key(s or "")  # noqa: E731
    covered = {(d, sk_of(sf)) for d, sf in PI_NAMED_ITEMS
               if any(x["document_id"] == d and sk_of(x["surface_form"]) == sk_of(sf) for x in re_corr)}
    counters = {
        "records_annotated": len(re_roles),
        "role_corrections": len(re_corr),
        "corrections_by_defect": dict(collections.Counter(x["defect_class"] for x in re_corr)),
        "component_records_reviewed": sum(1 for r in re_roles if r["component_role"]),
        "component_edges_reviewed": len(re_comp),
        "component_edges_over_mapped_as_active": len(over_mapped),
        "component_edges_with_generic_subject": sum(1 for x in re_comp if x["subject_is_generic_label"]),
        "component_roles": dict(collections.Counter(x["component_role"] for x in re_comp)),
        "value_rows_classified": sum(1 for r in re_roles if r["record_type"] in VALUE_TYPES),
        "quantity_semantics": dict(collections.Counter(
            r["quantity_semantics"] for r in re_roles if r["quantity_semantics"])),
        "kind_basis": dict(collections.Counter(
            r["kind_basis"] for r in re_roles if r["quantity_semantics"])),
        "undetermined_quantity_rows": len(unkind),
        "cross_kind_conflict_rows": sum(1 for r in re_roles if r["cross_kind_conflict"]),
        "rows_moved_out_of_performance": sum(1 for r in re_roles if r["exit_section_before"] == "出口F_催化性能"
                                             and r["target_column"] not in PERFORMANCE_COLUMNS),
        "rows_kept_in_performance": sum(1 for r in re_roles if r["exit_section_before"] == "出口F_催化性能"
                                        and r["target_column"] in PERFORMANCE_COLUMNS),
        "performance_target_rows": len(metric_rows),
        "provenance_classes": dict(collections.Counter(r["provenance_class"] for r in re_prov)),
        "provenance_confidence": dict(collections.Counter(r["provenance_confidence"] for r in re_prov)),
        "evidence_methods": dict(collections.Counter(r["evidence_method"] for r in re_roles)),
        "target_tables": dict(collections.Counter(r["target_table"] for r in re_roles)),
        "ir_available_for_documents": sorted(texts),
    }
    self_checks = {
        "ruler_controls_all_pass": ctl["controls_all_pass"],
        "every_record_annotated_exactly_once": (len(re_roles) == len(records)
                                                and len({r["row_uid"] for r in re_roles}) == len(re_roles)
                                                and len(re_prov) == len(records)),
        "annotation_row_set_equals_exit_row_set": {r["row_uid"] for r in re_roles}
        == {r["row_uid"] for r in records},
        "no_annotation_without_evidence_or_reason":
            all(r["evidence_quote"] or r["evidence_method"] in ("NO_ANCHORS_ON_RECORD", "NO_IR_TEXT_FOR_ANCHORS")
                for r in re_roles),
        "every_emitted_quote_survives_readback": not ungrounded,
        "no_correction_without_groundable_verbatim_evidence": not corr_ungrounded,
        "no_raw_material_mapped_as_active_component": not raw_as_active,
        "no_framework_type_mapped_as_active_component": not fw_as_active,
        "composition_rows_absent_from_performance_column": not loading_in_perf,
        "genuine_performance_rows_not_stripped": len(metric_rows) > 0,
        "undetermined_rows_carry_reason": all(r["undetermined_reason"] for r in unkind),
        "kind_basis_recorded_for_every_classified_value":
            all(r["kind_basis"] in ("TEXT_KEYWORD", "UNIT_DIMENSION_FALLBACK") for r in re_roles
                if r["quantity_semantics"] and r["quantity_semantics"] != "UNDETERMINED_QUANTITY_KIND"),
        "provenance_vocabulary_closed": not bad_prov,
        "provenance_confidence_matches_evidence_method":
            all((r["provenance_confidence"] == "SENTENCE_LEVEL")
                == (r["evidence_method"] == "VERBATIM_SENTENCE_IN_CITED_ELEMENT") for r in re_prov),
        "pi_named_defects_all_corrected": len(covered) == len(PI_NAMED_ITEMS),
        "component_edges_cover_every_reviewed_component":
            {x["component_record_id"] for x in re_comp} <= {r["record_id"] for r in re_roles if r["component_role"]},
        "over_mapped_count_matches_edges":
            counters["component_edges_over_mapped_as_active"]
            == sum(1 for x in re_comp if x["mapped_as_active_component_now"]
                   and not x["should_map_as_active_component"]),
        "manifest_counts_recompute_from_disk": (counters["records_annotated"] == len(roles)
                                                and counters["role_corrections"] == len(corrections)
                                                and counters["component_edges_reviewed"] == len(comp_split)
                                                and counters["provenance_classes"] == dict(collections.Counter(
                                                    r["provenance_class"] for r in prov))),
        "inputs_unmodified": {p.name: fusion.sha(p) for p in input_files} == input_sha,
    }
    ok = all(self_checks.values())
    per_doc = {}
    for d in sorted({r["document_id"] for r in re_roles}):
        rd = [r for r in re_roles if r["document_id"] == d]
        cd = [x for x in re_corr if x["document_id"] == d]
        per_doc[d] = {"records": len(rd), "corrections": len(cd),
                      "corrections_by_defect": dict(collections.Counter(x["defect_class"] for x in cd)),
                      "component_edges_over_mapped": sum(1 for x in re_comp
                                                         if x["document_id"] == d and x["over_mapped"]),
                      "quantity_undetermined": sum(1 for r in rd
                                                   if r["quantity_semantics"] == "UNDETERMINED_QUANTITY_KIND"),
                      "provenance": dict(collections.Counter(r["provenance_class"] for r in rd))}
    def case(d, sf):
        hit = next((x for x in re_corr if x["document_id"] == d and sk_of(x["surface_form"]) == sk_of(sf)), None)
        return {"document_id": d, "surface_form": sf, "corrected": hit is not None,
                "row": None if hit is None else {"record_id": hit["record_id"], "defect": hit["defect_class"],
                                                 "before": hit["before_label"], "after": hit["after_label"],
                                                 "role": hit["component_role"], "kind": hit["quantity_semantics"],
                                                 "provenance": hit["provenance_class"],
                                                 "quote": hit["evidence_quote"][:200]}}
    pi_case = [case(d, sf) for d, sf in PI_NAMED_ITEMS]
    fu003_loading = [{"record_id": r["record_id"], "surface_form": r["surface_form"],
                      "before": r["exit_section_before"], "after": f"{r['target_table']}:{r['target_column']}",
                      "kind": r["quantity_semantics"], "quote": r["evidence_quote"][:160]}
                     for r in re_roles if r["document_id"] == "FU003"
                     and r["quantity_semantics"] == "COMPOSITION_LOADING"]
    entity_from_external = [{"document_id": r["document_id"], "record_id": r["record_id"],
                             "record_type": r["record_type"], "surface_form": r["surface_form"],
                             "provenance_basis": r["provenance_basis"], "evidence_quote": r["evidence_quote"][:180]}
                            for r in re_roles if r["provenance_class"] == "EXTERNAL_CITATION"
                            and r["record_type"] in COMPONENT_TYPES + SAMPLE_TYPES]
    manifest = {
        "unit": "P5-S02.6 FINAL T04 科学角色及来源修正",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "llm_calls_made": 0,
        "result": "PASS" if ok else "FAIL",
        "source": {"final_knowledge": str(SRC), "entities": str(ENTDIR), "input_sha256": input_sha},
        "defect_locations_in_current_exit_consumers": {
            "活性组分列": "tools/pilot_final_tables.py:444-446,473 —— record_type=CatalystComponent 或"
                              "谓语 HAS_COMPONENT 即写进活性组分",
            "催化性能栏": "tools/pilot_final_tables.py:612,640-649 —— PERF_TYPES 含 QuantityRecord，"
                               "所有数值记录一律进 F_催化性能",
            "修复方式": "在数据层落 component_role / quantity_semantics / provenance_class 与目标表栏，"
                        "T07 出口与 T08 HTML 改为读取 roles/ 覆盖层，不再由 record_type 猜语义。",
        },
        "counters": counters,
        "per_document": per_doc,
        "pi_named_cases": pi_case,
        "fu003_loading_correction": fu003_loading,
        "controls": ctl,
        "self_checks": self_checks,
        "coverage_gaps": {
            "undetermined_quantity_rows": len(unkind),
            "undetermined_reasons": dict(collections.Counter(r["undetermined_reason"] for r in unkind)),
            "undetermined_row_uids": [r["row_uid"] for r in unkind],
            "rows_without_ir_text": counters["evidence_methods"].get("NO_IR_TEXT_FOR_ANCHORS", 0)
            + counters["evidence_methods"].get("NO_ANCHORS_ON_RECORD", 0),
            "entity_rows_whose_evidence_is_an_external_source": entity_from_external,
            "note": "锚点是段落/表块级、定位不到具体语句时语义类保持 UNDETERMINED，"
                    "不为填满表格给记录编造角色；根因在抽取层的锚点粒度与样品归属边（见 T03 coverage_gaps）。",
        },
        "findings": {
            "活性组分列误映射已修正": {
                "原材料被当作活性组分的边数": sum(1 for x in re_comp
                                              if x["component_role"].startswith("PREPARATION_RAW_MATERIAL")
                                              and x["mapped_as_active_component_now"]),
                "骨架类型被当作活性组分的边数": sum(1 for x in re_comp
                                              if x["component_role"] == "MATERIAL_CLASS_FRAMEWORK_TYPE"
                                              and x["mapped_as_active_component_now"]),
                "HAS_COMPONENT 边总 over-mapping 数": counters["component_edges_over_mapped_as_active"],
                "证据": "role_corrections.jsonl 的 RAW_MATERIAL_MAPPED_AS_ACTIVE_COMPONENT / "
                        "FRAMEWORK_TYPE_MAPPED_AS_ACTIVE_COMPONENT",
            },
            "催化性能栏误放已修正": {
                "从F_催化性能移出的记录数": counters["rows_moved_out_of_performance"],
                "留在催化性能栏的记录数": counters["rows_kept_in_performance"],
                "移出后各语义类": {k: v for k, v in counters["quantity_semantics"].items()
                                 if k != "UNDETERMINED_QUANTITY_KIND"},
                "证据": "role_corrections.jsonl 的 *_MAPPED_AS_PERFORMANCE 缺陷类",
            },
            "来源四分已落地": {
                "分布": counters["provenance_classes"],
                "置信度": counters["provenance_confidence"],
                "外部引用型实体记录": len(entity_from_external),
            },
            "保持未确定": {"语义类未定": counters["undetermined_quantity_rows"],
                            "原因": dict(collections.Counter(r["undetermined_reason"] for r in unkind))},
            "缺陷定位": "根因在出口消费者按 record_type/谓语猜语义（见 defect_locations_in_current_exit_consumers），"
                        "本单元只在数据层落覆盖层，未改 pilot_final_tables.py。",
        },
        "outputs": {p: str(OUT / p) for p in ("record_roles.jsonl", "role_corrections.jsonl",
                                              "component_role_split.jsonl", "provenance_split.jsonl")},
    }
    (OUT / "role_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"result": manifest["result"], "counters": counters, "self_checks": self_checks,
                      "failed_self_checks": [k for k, v in self_checks.items() if not v],
                      "pi_named_cases": pi_case, "fu003_loading_correction": fu003_loading[:8]},
                     ensure_ascii=False, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
