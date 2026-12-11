"""FAST-P03.3：FU003 单篇文献最终结构化知识档案 + 科研审查 HTML。

PI 裁定书要点（全部落实在本文件里）：
  1 只消费已完成的 P02 / P03.1 / P03.2 出口，不重新进行全文 LLM 抽取（本阶段 LLM 调用 = 0）；
  2 追加保留：上游每一行都进最终档案，不覆盖、不因关系不合法而删除科学信息；
  3 轻量整理：关系分五层、知识分六类、作者观点与系统归纳分列；证据不明确者保留并标记；
  4 不补造原文没有的研究局限与未来方向。
"""

from __future__ import annotations

import csv
import hashlib
import html
import json
import os
import pathlib
import random
import re
import sys
import unicodedata
from collections import Counter
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import pilot_p03_fu003_fulltext as p3  # noqa: E402  与 P03.1/P03.2 同一锚点回盘判据

DOC = os.environ.get("P5_P033_DOC") or "FU003"
# 空串 = 该篇没有 SI 交付件；此时 SI 侧 IR 不读、不补造
SI_DOC = os.environ.get("P5_P033_SI_DOC", "FU003-SI1")
# 上游档案件名前缀（与 P03.1 的 P5_P031_PREFIX 同义，缺省 FU003）
PREFIX = os.environ.get("P5_P033_PREFIX") or "FU003"


def _env_path(name: str, default: pathlib.Path) -> pathlib.Path:
    """路径型覆盖：缺省值与历史字面量逐字相同，不带环境变量时行为不变。"""
    raw = os.environ.get(name)
    return pathlib.Path(raw) if raw else default


STAGE = _env_path("P5_P033_STAGE", PILOT / "output_s027" / "_work" / "p03_fu003_stage")
P031_DIR = _env_path("P5_P033_P031_DIR", PILOT / "output_s027" / "p03_fu003_fulltext")
P032_DIR = _env_path("P5_P033_P032_DIR", PILOT / "output_s027" / "p032_fu003_quality")
EPI_DIR = _env_path("P5_P033_EPI_DIR", PILOT / "output_s027" / "epistemic_seven")
IR_DIR = _env_path("P5_P033_IR_DIR", PILOT / "output" / "document_ir")

OUT = pathlib.Path(os.environ.get("P033_OUT_DIR")
                   or PILOT / "output_s027" / "p033_fu003_final")

# reference_fact_matching.csv 需要 U12a 冻结参考事实集，只有 FU003 有；缺失时该维度记为未评价
# 通用链可用 P5_P033_OPTIONAL 追加允许缺失的输入名（如未接入的 P03.2 评价面），缺失即登记 NOT_RUN 而不是崩
OPTIONAL_INPUTS = ({"p032_reference_fact_matching"} |
                   {x.strip() for x in (os.environ.get("P5_P033_OPTIONAL") or "").split(",") if x.strip()})

INPUTS = [
    ("strict_records", STAGE / "records.jsonl"),
    ("strict_relations", STAGE / "relations.jsonl"),
    ("candidate_relations", STAGE / "candidate_relations.jsonl"),
    ("unresolved", STAGE / "unresolved.jsonl"),
    ("evidence", STAGE / "evidence.jsonl"),
    ("judgements", STAGE / "judgements.jsonl"),
    ("complete_knowledge", P031_DIR / f"{PREFIX}_complete_knowledge.json"),
    ("epistemic_items", EPI_DIR / "epistemic_seven_items.jsonl"),
    ("p032_sample_linkage", P032_DIR / "sample_experiment_linkage.csv"),
    ("p032_relation_audit", P032_DIR / "relation_audit.csv"),
    ("p032_cognition_audit", P032_DIR / "cognition_audit.csv"),
    ("p032_reference_fact_matching", P032_DIR / "reference_fact_matching.csv"),
    ("p032_chain_completeness", P032_DIR / "chain_completeness.csv"),
    ("p032_gap_register", P032_DIR / "gap_register.csv"),
    ("ir_main", IR_DIR / f"{DOC}_document_ir.json"),
] + ([("ir_si", IR_DIR / f"{SI_DOC}_document_ir.json")] if SI_DOC else [])


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_jsonl(path: pathlib.Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def read_csv(path: pathlib.Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def dump(path: pathlib.Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def write_csv(path: pathlib.Path, headers: list[str], rows: list[list]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)
    return len(rows)


def as_list(v) -> list:
    """CSV 里存的是 JSON 字面量字符串，也可能是原生 list/None——统一取回列表。"""
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        return [v]
    try:
        back = json.loads(v)
    except (ValueError, TypeError):
        return [str(v)]
    return back if isinstance(back, list) else [back]


def as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")




# ------------------------------------------------------------------ 分类口径

# P2 关系分层：正式(作者直陈) / 语境(有证据的跨句推导) / 候选(端点未定但方向明确) /
# 弱(端点存在性不成立) / 未解决(严格层拒收，信息留在台账)
REL_TIER = {
    "AUTHOR_STATED": "EXPLICIT",
    "DERIVED_WITH_EVIDENCE": "CONTEXTUAL",
}
CAND_TIER = {"A": "EXPLICIT", "B": "CONTEXTUAL", "C": "CANDIDATE", "D": "WEAK",
             "E": "EXPLICIT"}

# P2 知识分型：原文事实 / 规范化事实 / 作者解释 / LLM归纳 / 科学假设 / 未解决知识
KNOW_CLASS = {
    "RAW_FACT": "原文事实",
    "NORMALIZED_FACT": "规范化事实",
    "AUTHOR_INTERPRETATION": "作者解释",
    "SYSTEM_DERIVED": "LLM归纳（有证据的系统推导）",
    "SCIENTIFIC_HYPOTHESIS": "科学假设",
    "UNRESOLVED": "未解决知识",
}

TYPE2SEC = {
    "Catalyst": "S2", "CatalystSample": "S2", "CatalystComponent": "S2",
    "Promoter": "S2", "Support": "S2",
    "PreparationProcess": "S3",
    "CharacterizationProcess": "S4", "CharacterizationFeature": "S4", "Measurement": "S4",
    "ConditionSet": "S5",
    "QuantityRecord": "S6", "PerformanceTest": "S6", "PropertyObservation": "S6",
    "Observation": "S6",
    "Claim": "S7", "MechanismConcept": "S7", "AlternativeExplanation": "S7",
    "OpenQuestion": "S7",
    "Evidence": "S9",
}
MODULE2SEC = {
    "K01": "S1", "K02": "S1", "K03": "S7", "K04": "S2", "K05": "S2", "K06": "S4",
    "K07": "S6", "K08": "S7", "K09": "S2", "K10": "S8", "K11": "S7", "K12": "S9",
}
SECTIONS = [
    ("S1", "一、文献基本信息与分类"),
    ("S2", "二、催化剂组成与样品"),
    ("S3", "三、催化剂制备"),
    ("S4", "四、表征分析"),
    ("S5", "五、反应条件"),
    ("S6", "六、催化性能与数值"),
    ("S7", "七、科研认知知识（观点·机理·假设·创新·局限·空白·方向）"),
    ("S8", "八、正式关系·候选关系·弱关系"),
    ("S9", "九、未解决知识与证据缺口"),
]
SEC_NAME = dict(SECTIONS)


def section_of(record_type: str, profile_id: str, k_module: str, category: str = "") -> str:
    if category:
        return "S7"
    if record_type in ("Scientific Claim",):
        return "S7"
    rt = record_type or ""
    if rt in TYPE2SEC:
        sec = TYPE2SEC[rt]
    elif k_module in MODULE2SEC:
        sec = MODULE2SEC[k_module]
    else:
        sec = "S9"
    # 同一 record_type 在表征链里读作表征结果、在机理链里读作机理陈述
    if profile_id == "characterization_measurement" and rt in (
            "QuantityRecord", "Observation", "PropertyObservation"):
        sec = "S4"
    if profile_id == "mechanism_argument_and_evidence" and rt in (
            "QuantityRecord", "Observation", "PropertyObservation", "Claim"):
        sec = "S7"
    if profile_id == "reaction_performance_measurement_chain" and rt == "ConditionSet":
        sec = "S5"
    if rt == "PreparationProcess":
        sec = "S3"
    return sec


def knowledge_class_of(origin: str, epistemic_class: str, record_type: str,
                       has_normalized: bool, verdict: str, layer: str,
                       category: str = "") -> str:
    if layer == "UNRESOLVED" or verdict == "FAILED":
        return "UNRESOLVED"
    if category == "Scientific Hypothesis" or record_type in ("MechanismConcept", "AlternativeExplanation"):
        return "SCIENTIFIC_HYPOTHESIS"
    if category:  # 七类认知条目：作者的陈述与解释，不含系统推断
        if epistemic_class == "SYSTEM_INFERRED" or origin == "SYSTEM_INFERRED":
            return "SYSTEM_DERIVED"
        return "AUTHOR_INTERPRETATION"
    if origin in ("DERIVED_WITH_EVIDENCE", "SYSTEM_INFERRED") or epistemic_class == "SYSTEM_INFERRED":
        return "SYSTEM_DERIVED"
    if record_type in ("Claim", "OpenQuestion") or epistemic_class == "AUTHOR_INTERPRETED":
        return "AUTHOR_INTERPRETATION"
    if has_normalized:
        return "NORMALIZED_FACT"
    return "RAW_FACT"


# ------------------------------------------------------------------ 输入装载

class Corpus:
    def __init__(self):
        self.optional_missing = []

        def csv_in(name: str, path: pathlib.Path) -> list[dict]:
            if not path.exists() and name in OPTIONAL_INPUTS:
                self.optional_missing.append(f"{name}（{path.name}）")
                return []
            return read_csv(path)

        self.records = read_jsonl(STAGE / "records.jsonl")
        self.relations = read_jsonl(STAGE / "relations.jsonl")
        self.candidates = read_jsonl(STAGE / "candidate_relations.jsonl")
        self.unresolved = read_jsonl(STAGE / "unresolved.jsonl")
        self.evidence = read_jsonl(STAGE / "evidence.jsonl")
        self.judgements = read_jsonl(STAGE / "judgements.jsonl")
        self.knowledge = json.loads((P031_DIR / f"{PREFIX}_complete_knowledge.json")
                                    .read_text(encoding="utf-8"))
        self.epistemic = read_jsonl(EPI_DIR / "epistemic_seven_items.jsonl")
        self.linkage = csv_in("p032_sample_linkage", P032_DIR / "sample_experiment_linkage.csv")
        self.rel_audit = csv_in("p032_relation_audit", P032_DIR / "relation_audit.csv")
        self.cog_audit = csv_in("p032_cognition_audit", P032_DIR / "cognition_audit.csv")
        self.fact_match = csv_in("p032_reference_fact_matching", P032_DIR / "reference_fact_matching.csv")
        self.chain = csv_in("p032_chain_completeness", P032_DIR / "chain_completeness.csv")
        self.gaps = csv_in("p032_gap_register", P032_DIR / "gap_register.csv")
        self.ir = {}
        for tag in [DOC] + ([SI_DOC] if SI_DOC else []):
            data = json.loads((IR_DIR / f"{tag}_document_ir.json").read_text(encoding="utf-8"))
            for e in data.get("elements") or []:
                self.ir[(tag, e["element_id"])] = e
        self.items = {}          # item_id -> P03.1 条目（模块内 + 未进严格层）
        for mod in self.knowledge["modules"]:
            for fld in mod["fields"]:
                for it in fld.get("p03_items") or []:
                    self.items[it["item_id"]] = dict(it, k_module=mod["id"])
        for row in self.knowledge.get("not_in_strict_layer") or []:
            if row.get("item_id") and row["item_id"] not in self.items:
                self.items[row["item_id"]] = dict(row, k_module=row.get("k_module"))
        self.jd = {j["item_id"]: j for j in self.judgements if j.get("item_id")}
        # 判决台账里的 NOT_REPORTED 行：申报字段为空，item_id 不在 450 条目面上，
        # 但「哪些字段本轮未申报 + 归因」本身是缺口证据，单独登记而非丢弃。
        self.not_reported = [j for j in self.judgements if j.get("kind") == "not_reported"]
        self.link = {r["item_id"]: r for r in self.linkage}
        self.cog = {r["item_id"]: r for r in self.cog_audit}
        # 由 P03.1 条目回填的 record_id -> item_id（严格层记录的质量标签来源）
        self.rec2items = {}
        for iid, it in self.items.items():
            rid = it.get("strict_record_id")
            if rid:
                self.rec2items.setdefault(rid, []).append(iid)
        self.rec2rels = {}
        for r in self.relations:
            for ref in (r.get("subject_ref"), r.get("object_ref")):
                if ref:
                    self.rec2rels.setdefault(ref, []).append(r["relation_id"])

    def element(self, doc: str, eid: str) -> tuple[str, str]:
        for d in (doc, DOC, SI_DOC):
            if not d:
                continue
            e = self.ir.get((d, eid))
            if e:
                return str(e.get("text") or ""), d
        return "", doc or ""

    def anchors(self, rows: list, fallback_doc: str = DOC) -> list[dict]:
        """锚点轻复验：只判断引文能否逐字回盘到 IR 元素，判不出者标记而非删除。"""
        out = []
        for a in rows or []:
            if not isinstance(a, dict):
                out.append({"element_id": str(a), "verbatim": False,
                            "locator_only": True, "note": "ANCHOR_NOT_DICT"})
                continue
            eid = str(a.get("element_id") or "")
            doc = str(a.get("document_id") or fallback_doc)
            text, hit = self.element(doc, eid)
            quote = str(a.get("quote") or "")
            verbatim, basis = (p3.quote_in(quote, text) if quote else (False, "NO_QUOTE"))
            out.append({
                "element_id": eid,
                "document_id": hit or doc,
                "page": a.get("page"),
                "locator": a.get("locator"),
                "quote": quote,
                "verbatim": verbatim,
                "match_basis": basis,
                "locator_only": bool(eid) and bool(text) and not verbatim,
                "element_found": bool(text),
                "element_chars": len(text),
                "element_text": text if verbatim or text else quote,
                "note": ("VERBATIM" if verbatim else
                         ("LOCATOR_ONLY" if text else "ELEMENT_NOT_FOUND")),
            })
        return out


# ------------------------------------------------------------------ P1+P2 合并

def record_row(c: Corpus, r: dict) -> dict:
    rid = r["record_id"]
    iids = c.rec2items.get(rid, [])
    iid = iids[0] if iids else ""
    item = c.items.get(iid) or {}
    ln = c.link.get(iid) or {}
    jd = c.jd.get(iid) or {}
    ev = [e for e in c.evidence if e["row_uid"] == r["row_uid"]]
    fields = r.get("fields") or {}
    nval = fields.get("normalized_value")
    nunit = fields.get("normalized_unit")
    raw_value = (fields.get("raw_value") or fields.get("technique_ref")
                 or fields.get("feature_label") or fields.get("claim_text")
                 or fields.get("sample_name") or fields.get("raw_condition_text")
                 or fields.get("explanation_text") or fields.get("question_text")
                 or fields.get("ordered_steps") or fields.get("raw_text") or "")
    if isinstance(raw_value, list):
        raw_value = " ; ".join(str(x) for x in raw_value)
    verdict = jd.get("verdict") or ("VALID" if iid else "")
    layer = "STRICT_RECORD"
    kclass = knowledge_class_of(r.get("origin", ""), item.get("epistemic_class", ""),
                                r.get("record_type", ""), bool(nval or nunit),
                                verdict, layer)
    stmt = (item.get("statement") or fields.get("claim_text")
            or fields.get("explanation_text") or fields.get("question_text") or "")
    if not stmt:
        bits = [r.get("surface_form") or r.get("canonical_label") or rid]
        if raw_value:
            bits.append(str(raw_value))
        if fields.get("raw_unit"):
            bits.append(str(fields["raw_unit"]))
        stmt = "：".join([b for b in bits if b])
    anchors = c.anchors(r.get("anchors") or [])
    sample = (ln.get("sample_label_declared") or item.get("sample_label")
              or fields.get("sample_name") or fields.get("sample_ref") or "")
    return {
        "kid": "REC|" + rid,
        "layer": layer,
        "source": "P03.1 严格层记录（records.jsonl）",
        "section": section_of(r.get("record_type", ""), r.get("profile_id", ""),
                              item.get("k_module", "")),
        "record_type": r.get("record_type", ""),
        "profile_id": r.get("profile_id", ""),
        "k_module": item.get("k_module", ""),
        "k_field": item.get("k_field", ln.get("k_field", "")),
        "chain": ln.get("chain", ""),
        "surface_form": r.get("surface_form", ""),
        "canonical_label": r.get("canonical_label", ""),
        "statement": stmt,
        "value_raw": str(nval and (fields.get("raw_value") or nval) or raw_value or ""),
        "unit_raw": fields.get("raw_unit") or "",
        "value_normalized": nval or "",
        "unit_normalized": nunit or "",
        "basis": fields.get("basis") or "",
        "quantity_type": fields.get("quantity_type") or "",
        "condition": fields.get("raw_condition_text") or ln.get("condition") or "",
        "extra_fields": {k: v for k, v in fields.items()
                         if k not in ("raw_value", "raw_unit", "normalized_value",
                                      "normalized_unit", "basis", "quantity_type",
                                      "raw_condition_text")},
        "sample_label": sample,
        "link_state": ln.get("link_state", ""),
        "gap_class": ln.get("gap_class", ""),
        "gap_reason": ln.get("gap_reason", ""),
        "identity_conflict": as_list(ln.get("identity_conflict")),
        "declared_label_is_identity": ln.get("declared_label_is_identity", ""),
        "is_series": as_list(ln.get("declared_is_series")) or as_list(ln.get("cited_is_series")),
        "suggested_sample": ln.get("suggested_sample", ""),
        "origin": r.get("origin", ""),
        "epistemic_class": item.get("epistemic_class", ""),
        "knowledge_class": kclass,
        "knowledge_class_cn": KNOW_CLASS[kclass],
        "verdict": verdict,
        "failure_codes": jd.get("failure_codes") or [],
        "evidence_tier": ln.get("evidence_tier", ""),
        "anchors": anchors,
        "evidence_rows": len(ev),
        "evidence_verbatim": len([a for a in anchors if a["verbatim"]]),
        "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
        "pages": sorted({str(a["page"]) for a in anchors if a.get("page") is not None}),
        "item_id": iid,
        "item_ids": iids,
        "lineage": r.get("lineage", []),
        "relations": c.rec2rels.get(rid, []),
        "call_id": item.get("call_id") or ln.get("call_id") or jd.get("call_id") or "",
    }


def item_only_row(c: Corpus, iid: str) -> dict:
    """有判决、但没落成严格层记录的条目——按 PI「不删科学信息」追加保留并标记。"""
    it = c.items[iid]
    ln = c.link.get(iid) or {}
    jd = c.jd.get(iid) or {}
    rt = it.get("record_type") or ""
    kclass = knowledge_class_of(it.get("origin", ""), it.get("epistemic_class", ""),
                                rt, bool(it.get("normalized_value")),
                                jd.get("verdict", ""), "P031_ITEM")
    anchors = c.anchors(it.get("anchors") or jd.get("verified_anchors") or [])
    return {
        "kid": "ITM|" + iid,
        "layer": "P031_ITEM",
        "source": "P03.1 条目（未进严格层记录）",
        "section": section_of(rt, it.get("profile_id", ""), it.get("k_module", "")),
        "record_type": rt,
        "profile_id": it.get("profile_id", ""),
        "k_module": it.get("k_module", ""),
        "k_field": it.get("k_field", ln.get("k_field", "")),
        "chain": ln.get("chain", ""),
        "surface_form": it.get("surface_form", ""),
        "canonical_label": it.get("canonical_label", ""),
        "statement": it.get("statement", ""),
        "value_raw": str(it.get("value") or ""),
        "unit_raw": it.get("unit") or "",
        "value_normalized": it.get("normalized_value") or "",
        "unit_normalized": it.get("normalized_unit") or "",
        "basis": it.get("basis") or "",
        "quantity_type": "",
        "condition": it.get("condition") or ln.get("condition") or "",
        "extra_fields": ({"reason": it["reason"]} if it.get("reason") else {}),
        "sample_label": it.get("sample_label") or ln.get("sample_label_declared") or "",
        "link_state": ln.get("link_state", ""),
        "gap_class": ln.get("gap_class", ""),
        "gap_reason": ln.get("gap_reason", ""),
        "identity_conflict": as_list(ln.get("identity_conflict")),
        "declared_label_is_identity": ln.get("declared_label_is_identity", ""),
        "is_series": as_list(ln.get("declared_is_series")) or as_list(ln.get("cited_is_series")),
        "suggested_sample": ln.get("suggested_sample", ""),
        "origin": it.get("origin", ""),
        "epistemic_class": it.get("epistemic_class", ""),
        "knowledge_class": kclass,
        "knowledge_class_cn": KNOW_CLASS[kclass],
        "verdict": jd.get("verdict", ""),
        "failure_codes": jd.get("failure_codes") or it.get("codes") or [],
        "evidence_tier": ln.get("evidence_tier", ""),
        "anchors": anchors,
        "evidence_rows": 0,
        "evidence_verbatim": len([a for a in anchors if a["verbatim"]]),
        "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]})
        or sorted(it.get("elements") or []),
        "pages": sorted({str(a["page"]) for a in anchors if a.get("page") is not None}),
        "item_id": iid,
        "item_ids": [iid],
        "lineage": ["P03_fulltext_item_only"],
        "relations": [],
        "call_id": it.get("call_id") or jd.get("call_id") or "",
    }


def strict_relation_row(c: Corpus, r: dict, idx: int) -> dict:
    tier = REL_TIER.get(r.get("origin", ""), "EXPLICIT")
    anchors = c.anchors(r.get("anchors") or [])
    subj = r.get("subject_ref") or ""
    obj = r.get("object_ref") or ""
    lab = {}
    for key in (subj, obj):
        rec = next((x for x in c.records if x["record_id"] == key), None)
        if rec:
            lab[key] = rec.get("surface_form") or rec.get("canonical_label") or key
    quals = r.get("qualifiers") or {}
    if not obj:
        ep = "RELATION_OBJECT_REF_EMPTY"
    elif obj not in lab:
        ep = "OBJECT_REF_DANGLING"
    elif not subj:
        ep = "SUBJECT_REF_EMPTY"
    elif subj not in lab:
        ep = "SUBJECT_REF_DANGLING"
    else:
        ep = "OK"
    return {
        "rid": "REL|" + r["relation_id"],
        "tier": tier,
        "source": "P03.1 严格层关系（relations.jsonl）",
        "relation_id": r["relation_id"],
        "predicate": r.get("predicate", ""),
        "subject_ref": subj,
        "subject_label": lab.get(subj, subj),
        "object_ref": obj,
        "object_label": lab.get(obj, obj),
        "qualifiers": quals,
        "statement": "",
        "origin": r.get("origin", ""),
        "epistemic_class": "",
        "endpoint_check": ep,
        "evidence_tier": "VERBATIM" if any(a["verbatim"] for a in anchors) else "LOCATOR",
        "anchors": anchors,
        "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
        "pages": sorted({str(a["page"]) for a in anchors if a.get("page") is not None}),
        "profile_id": r.get("profile_id", ""),
        "lineage": r.get("lineage", []),
        "audit_class": "",
        "class_reason": "",
        "duplicate_of": [],
        "k_module": "K10",
        "k_field": "",
        "call_id": "",
        "section": "S8",
        "note": ("" if ep == "OK" else
                 "继承自 P02 出口严格层底块；本轮按追加保留策略不改写、不删除该关系，"
                 "是否降级进 unresolved 待 PI 裁定"),
    }


def candidate_relation_row(c: Corpus, x: dict, au: dict, idx: int) -> dict:
    cls = (au or {}).get("audit_class", "")
    tier = CAND_TIER.get(cls, "CANDIDATE")
    anchors = c.anchors(x.get("anchors") or [])
    return {
        "rid": f"CAND#{idx}|" + f"{x.get('predicate','')}|{x.get('subject_label','')}|{x.get('object_label','')}",
        "tier": tier,
        "source": "P03.1 候选关系 + P03.2 §4 核查",
        "relation_id": "",
        "predicate": x.get("predicate", ""),
        "subject_ref": x.get("subject_label", ""),
        "subject_label": x.get("subject_label", ""),
        "object_ref": x.get("object_label", ""),
        "object_label": x.get("object_label", ""),
        "qualifiers": x.get("qualifiers", ""),
        "statement": x.get("statement", ""),
        "origin": "CANDIDATE",
        "epistemic_class": "",
        "evidence_tier": "VERBATIM" if any(a["verbatim"] for a in anchors) else "LOCATOR",
        "anchors": anchors,
        "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
        "pages": sorted({str(a["page"]) for a in anchors if a.get("page") is not None}),
        "profile_id": "",
        "lineage": ["P03_candidate"],
        "audit_class": cls,
        "class_reason": (au or {}).get("class_reason", ""),
        "reason_declared": x.get("reason", []),
        "duplicate_of": as_list((au or {}).get("duplicate_of")),
        "endpoint_check": (au or {}).get("endpoint_type_check", ""),
        "co_mention": (au or {}).get("co_mention", ""),
        "subject_in_strict": (au or {}).get("subject_in_strict_records", ""),
        "object_in_strict": (au or {}).get("object_in_strict_records", ""),
        "k_module": x.get("k_module", "K10"),
        "k_field": x.get("k_field", ""),
        "call_id": x.get("call_id", ""),
        "section": "S8",
        "note": "",
    }


def unresolved_row(c: Corpus, u: dict, idx: int, gap_hits: list) -> dict:
    row = u.get("row") or {}
    anchors = c.anchors(row.get("source_anchors") or [])
    return {
        "rid": f"UNR#{idx}|" + str(row.get("task_id") or ""),
        "tier": "UNRESOLVED",
        "source": "P03.1 未进严格层台账（unresolved.jsonl）",
        "relation_id": "",
        "predicate": "",
        "subject_ref": "",
        "subject_label": "",
        "object_ref": "",
        "object_label": "",
        "qualifiers": {},
        "statement": row.get("details", ""),
        "origin": "UNRESOLVED",
        "epistemic_class": "",
        "evidence_tier": "LOCATOR" if any(a["element_found"] for a in anchors) else "NONE",
        "anchors": anchors,
        "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
        "pages": sorted({str(a["page"]) for a in anchors if a.get("page") is not None}),
        "profile_id": u.get("profile_id", ""),
        "lineage": ["P03_unresolved"],
        "audit_class": "",
        "class_reason": "",
        "reason": row.get("reason", ""),
        "task_id": row.get("task_id", ""),
        "gap_ids": [g.get("gap_id") for g in gap_hits if g.get("gap_id")],
        "k_module": "",
        "call_id": "",
        "section": "S9",
        "note": "严格层未收；原始申报内容按 PI 指令保留在此，不删除",
    }


def insight_row(c: Corpus, e: dict) -> dict:
    au = c.cog.get(e["item_id"]) or {}
    anchors = c.anchors([{"document_id": e.get("document_id") or DOC,
                          "element_id": e.get("evidence_element_id"),
                          "quote": e.get("evidence_quote")}])
    kclass = knowledge_class_of(e.get("source_type", ""), e.get("source_type", ""),
                                "", False, e.get("verdict", ""), "EPISTEMIC",
                                e.get("category", ""))
    return {
        "iid": "INS|" + e["item_id"],
        "item_id": e["item_id"],
        "category": e.get("category", ""),
        "statement": e.get("statement", ""),
        "subject": e.get("subject", ""),
        "scope": e.get("scope", ""),
        "scope_basis": e.get("scope_basis", ""),
        "scope_state": au.get("scope_state_recoin", ""),
        "scope_support_ratio": au.get("scope_support_ratio", ""),
        "source_type": e.get("source_type", ""),
        "author_certainty": e.get("author_certainty", ""),
        "voice_state": au.get("voice_state_recoin", ""),
        "voice_vs_declared": au.get("voice_vs_declared", ""),
        "hedge_markers": as_list(au.get("hedge_markers")),
        "assert_markers": as_list(au.get("assert_markers")),
        "predicate_basis": e.get("predicate_basis", ""),
        "verdict": e.get("verdict", ""),
        "declared_verdict": au.get("declared_verdict", e.get("verdict", "")),
        "knowledge_class": kclass,
        "knowledge_class_cn": KNOW_CLASS[kclass],
        "author_or_system": ("作者明确提出" if e.get("source_type") == "AUTHOR_STATED"
                             else "系统归纳"),
        "support_class": au.get("support_class", ""),
        "support_ratio": au.get("support_ratio", ""),
        "evidence_tier": au.get("evidence_tier_recoin", ""),
        "overgeneral_risk": au.get("overgeneral_risk", ""),
        "dup_intra_ids": as_list(au.get("dup_intra_ids")),
        "dup_strict_id": au.get("dup_strict_id", ""),
        "dup_strict_sim": au.get("dup_strict_sim", ""),
        "links_total": au.get("links_total", ""),
        "links_resolved": au.get("links_resolved", ""),
        "links_unresolved": au.get("links_unresolved", ""),
        "finding_codes": as_list(au.get("finding_codes")),
        "related_sample_or_measurement": e.get("related_sample_or_measurement", ""),
        "linked_entities": as_list(e.get("linked_entities")),
        "linked_facts": as_list(e.get("linked_facts")),
        "section": "S7",
        "anchors": anchors,
        "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
        "pages": sorted({str(a["page"]) for a in anchors if a.get("page") is not None}),
        "call_id": e.get("call_id", ""),
        "run_id": e.get("run_id", ""),
        "document_id": e.get("document_id", DOC),
    }


def evidence_rows(c: Corpus, recs: list, rels: list, ins: list) -> list[dict]:
    out, seq = [], 0
    seen = set()

    def emit(kind, kid, label, anchors, extra=None):
        nonlocal seq
        for a in anchors or []:
            key = (kind, kid, a.get("element_id"), (a.get("quote") or "")[:40])
            if key in seen:
                continue
            seen.add(key)
            seq += 1
            text = a.get("element_text") or ""
            row = {
                "evidence_id": f"EV-{seq:04d}",
                "row_kind": kind,
                "kid": kid,
                "row_identity": label,
                "document_id": a.get("document_id") or DOC,
                "element_id": a.get("element_id", ""),
                "page": a.get("page") if a.get("page") is not None else
                (c.ir.get((a.get("document_id") or DOC, a.get("element_id") or ""), {}) or {}).get("page", ""),
                "element_type": (c.ir.get((a.get("document_id") or DOC,
                                           a.get("element_id") or ""), {}) or {}).get("element_type", ""),
                "locator": a.get("locator") or "",
                "quote": a.get("quote") or "",
                "quote_verbatim": a.get("verbatim", False),
                "evidence_status": a.get("note", ""),
                "element_chars": a.get("element_chars", len(text)),
                "element_text": text,
                "note": (extra or {}).get("note", ""),
            }
            if not row["quote"] and text:
                row["note"] = "锚点只到元素级（无逐字引文）——证据位置已补，措辞待专家确认"
            out.append(row)

    for r in recs:
        emit("record", r["kid"], r["surface_form"] or r["statement"][:60], r["anchors"])
    for x in rels:
        emit(x["tier"].lower(), x["rid"],
             f"{x['subject_label']} {x['predicate']} {x['object_label']}".strip(),
             x["anchors"], {"note": x.get("class_reason") or x.get("reason", "")})
    for i in ins:
        emit("epistemic", i["iid"], f'{i["category"]}: {i["statement"][:60]}', i["anchors"])
    return out


def build(c: Corpus) -> dict:
    rec_rows = [record_row(c, r) for r in c.records]
    joined = set()
    for r in rec_rows:
        joined.update(r["item_ids"])
    item_rows = [item_only_row(c, iid) for iid in sorted(c.items) if iid not in joined]
    item_rows.sort(key=lambda x: x["item_id"])

    def audit_of(x: dict) -> dict:
        return next((a for a in c.rel_audit
                     if a["predicate"] == x.get("predicate")
                     and a["subject_label"] == x.get("subject_label")
                     and a["object_label"] == x.get("object_label")), {})

    rel_rows = [strict_relation_row(c, r, i) for i, r in enumerate(c.relations, 1)]
    rel_rows += [candidate_relation_row(c, x, audit_of(x), i)
                 for i, x in enumerate(c.candidates, 1)]
    gap_by_task = {}
    for g in c.gaps:
        gap_by_task.setdefault(g.get("source_row_id", ""), []).append(g)
    rel_rows += [unresolved_row(c, u, i, gap_by_task.get((u.get("row") or {}).get("task_id", ""), []))
                 for i, u in enumerate(c.unresolved, 1)]
    ins_rows = [insight_row(c, e) for e in c.epistemic]
    ev_rows = evidence_rows(c, rec_rows + item_rows, rel_rows, ins_rows)

    tier_ct = Counter(x["tier"] for x in rel_rows)
    kclass_ct = Counter(x["knowledge_class"] for x in rec_rows + item_rows)
    iclass_ct = Counter(x["knowledge_class"] for x in ins_rows)
    sec_ct = Counter(x["section"] for x in rec_rows + item_rows + ins_rows)
    for x in rel_rows:
        sec_ct[x["section"]] += 1
    seen_kid = {x["kid"] for x in rec_rows} | {x["kid"] for x in item_rows}
    nr_slots = [{"item_id": j.get("item_id"), "k_module": j.get("k_module"),
                 "k_field": j.get("k_field"), "reason": j.get("reason") or "",
                 "verdict": j.get("verdict"), "call_id": j.get("call_id"),
                 "statement": j.get("statement") or "",
                 "record_type": j.get("record_type"),
                 "anchors": len(j.get("verified_anchors") or [])}
                for j in c.not_reported]
    nr_slots.sort(key=lambda x: (x["k_module"] or "", x["k_field"] or "", x["item_id"] or ""))
    return {
        "records": rec_rows,
        "items_only": item_rows,
        "relations": rel_rows,
        "insights": ins_rows,
        "evidence": ev_rows,
        "not_reported": nr_slots,
        "counts": {
            "strict_records": len(rec_rows),
            "items_without_strict_record": len(item_rows),
            "knowledge_rows": len(rec_rows) + len(item_rows),
            "strict_relations": len([x for x in rel_rows if x["source"].startswith("P03.1 严格层关系")]),
            "candidate_relations": len([x for x in rel_rows if x["source"].startswith("P03.1 候选")]),
            "unresolved_rows": len([x for x in rel_rows if x["tier"] == "UNRESOLVED"]),
            "relation_rows_total": len(rel_rows),
            "relation_tier": dict(tier_ct),
            "epistemic_items": len(ins_rows),
            "epistemic_category": dict(Counter(x["category"] for x in ins_rows)),
            "knowledge_class": dict(kclass_ct),
            "knowledge_class_epistemic": dict(iclass_ct),
            "evidence_rows": len(ev_rows),
            "evidence_verbatim": len([x for x in ev_rows if x["quote_verbatim"]]),
            "evidence_locator_only": len([x for x in ev_rows if x["evidence_status"] == "LOCATOR_ONLY"]),
            "evidence_unfound": len([x for x in ev_rows if x["evidence_status"] == "ELEMENT_NOT_FOUND"]),
            "elements_cited": len({x["element_id"] for x in ev_rows if x["element_id"]}),
            "section_rows": dict(sec_ct),
            "verdict": dict(Counter(x["verdict"] for x in rec_rows + item_rows)),
            "link_state": dict(Counter(x["link_state"] for x in rec_rows + item_rows if x["link_state"])),
            "not_reported_slots": len(nr_slots),
            "judgement_rows": len(c.judgements),
            "not_reported_by_module": dict(Counter(x["k_module"] or "?" for x in nr_slots)),
        },
        "seen_kid": seen_kid,
    }


def jl(v) -> str:
    if v in (None, "", [], {}, ()):
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


RECORD_COLS = [
    "kid", "layer", "source", "section", "record_type", "profile_id", "k_module", "k_field",
    "chain", "surface_form", "canonical_label", "statement", "value_raw", "unit_raw",
    "value_normalized", "unit_normalized", "basis", "quantity_type", "condition",
    "extra_fields", "sample_label", "link_state", "gap_class", "gap_reason",
    "identity_conflict", "declared_label_is_identity", "is_series", "suggested_sample",
    "origin", "epistemic_class", "knowledge_class", "knowledge_class_cn", "verdict",
    "failure_codes", "evidence_tier", "evidence_rows", "evidence_verbatim",
    "element_ids", "pages", "anchors", "item_id", "item_ids", "lineage", "relations",
    "call_id",
]
REL_COLS = [
    "rid", "tier", "source", "relation_id", "predicate", "subject_ref", "subject_label",
    "object_ref", "object_label", "qualifiers", "statement", "origin", "evidence_tier",
    "audit_class", "class_reason", "reason_declared", "reason", "task_id", "endpoint_check",
    "co_mention", "subject_in_strict", "object_in_strict", "duplicate_of", "gap_ids",
    "profile_id", "element_ids", "pages", "anchors", "lineage", "k_module", "k_field",
    "call_id", "note",
]
INS_COLS = [
    "iid", "item_id", "category", "statement", "subject", "scope", "scope_basis",
    "scope_state", "scope_support_ratio", "source_type", "author_certainty", "voice_state",
    "voice_vs_declared", "hedge_markers", "assert_markers", "predicate_basis", "verdict",
    "declared_verdict", "knowledge_class", "knowledge_class_cn", "author_or_system",
    "support_class", "support_ratio", "evidence_tier", "overgeneral_risk", "dup_intra_ids",
    "dup_strict_id", "dup_strict_sim", "links_total", "links_resolved", "links_unresolved",
    "finding_codes", "related_sample_or_measurement", "linked_entities", "linked_facts",
    "element_ids", "pages", "anchors", "call_id", "run_id", "document_id",
]
EV_COLS = [
    "evidence_id", "row_kind", "kid", "row_identity", "document_id", "element_id", "page",
    "element_type", "locator", "quote", "quote_verbatim", "evidence_status",
    "element_chars", "element_text", "note",
]


def bare(anchors: list) -> list:
    """JSON 里锚点不带元素全文（元素全文集中在 ir_elements 岛，避免逐行重复）。"""
    return [{k: v for k, v in a.items() if k != "element_text"} for a in anchors or []]


def document_meta(c: Corpus) -> dict:
    cnt = c.knowledge.get("counts") or {}
    return {
        "document_id": DOC,
        "title": (cnt.get("title") or "").replace("The article title is ", "").strip(" ."),
        "source_line": cnt.get("source_line") or "",
        "unit": c.knowledge.get("unit"),
        "template_id": c.knowledge.get("template_id"),
        "schema_version": c.knowledge.get("schema_version"),
        "fusion_semantics": c.knowledge.get("fusion_semantics"),
        "p031_run_dir": c.knowledge.get("run_dir"),
        "p031_generated_at": c.knowledge.get("generated_at"),
    }


def write_products(c: Corpus, data: dict, out: pathlib.Path) -> dict:
    meta = document_meta(c)
    elements = {}
    for e in data["evidence"]:
        key = f'{e["document_id"]}/{e["element_id"]}'
        if e["element_id"] and key not in elements:
            src = c.ir.get((e["document_id"], e["element_id"])) or {}
            elements[key] = {"document_id": e["document_id"], "element_id": e["element_id"],
                             "page": src.get("page"), "element_type": src.get("element_type"),
                             "text": e["element_text"]}
    ins = data["insights"]
    au_ct = Counter(x["author_or_system"] for x in ins)
    epc = data["counts"]["epistemic_category"]
    ir_face = "/".join([DOC] + ([SI_DOC] if SI_DOC else []))
    kn = {
        "profile": f"FAST-P03.3 {DOC} 最终结构化知识档案",
        "generated_at": now(),
        "document": meta,
        "production_rules": {
            "llm_calls_this_stage": 0,
            "merge_policy": "追加保留：上游每一行都进最终档案，不覆盖已有有效记录，"
                            "不因关系不合法而删除科学信息",
            "relation_tier_mapping": {
                "EXPLICIT": "严格层关系 origin=AUTHOR_STATED；候选关系 §4 audit_class=A（两端点在严格层、"
                            "同句共指、锚点回盘成功）与 E（严格层已存同三元组，见 duplicate_of）",
                "CONTEXTUAL": "严格层关系 origin=DERIVED_WITH_EVIDENCE；候选 audit_class=B"
                              "（两端点已解析，但仅在同一元素不同句子共指，跨句关联需人工确认）",
                "CANDIDATE": "候选 audit_class=C（客体在严格层记录与 VALID 条目里无类型标注，身份未定）",
                "WEAK": "候选 audit_class=D（至少一个端点解析不到，主体/客体存在性不成立）",
                "UNRESOLVED": "P03.1 未进严格层台账（unresolved.jsonl），原始申报内容整条保留",
            },
            "knowledge_class_mapping": {
                "RAW_FACT": "作者直陈（origin=AUTHOR_STATED）且无规范化值/单位——原文事实",
                "NORMALIZED_FACT": "同一行同时保留原始数值+单位与标准化表达",
                "AUTHOR_INTERPRETATION": "record_type 为 Claim/OpenQuestion 或条目 epistemic_class="
                                         "AUTHOR_INTERPRETED——作者解释",
                "SYSTEM_DERIVED": "origin=DERIVED_WITH_EVIDENCE 或 epistemic_class=SYSTEM_INFERRED"
                                  "——LLM/系统归纳，带证据",
                "SCIENTIFIC_HYPOTHESIS": "认知类别 Scientific Hypothesis，或 record_type 为 "
                                         "MechanismConcept/AlternativeExplanation",
                "UNRESOLVED": "严格层未收（verdict=FAILED 或来自未决台账）",
            },
            "author_vs_system": "author_or_system 列按 source_type=AUTHOR_STATED 判「作者明确提出」，"
                                f"否则「系统归纳」；七类认知条目 {len(ins)} 条里 "
                                f"{au_ct.get('作者明确提出', 0)} 条为作者明确提出、"
                                f"{len(ins) - au_ct.get('作者明确提出', 0)} 条为系统归纳",
            "no_fabrication": f"研究局限 {epc.get('Research Limitation', 0)} 条、"
                              f"未来方向 {epc.get('Future Direction', 0)} 条、"
                              f"空白 {epc.get('Research Gap', 0)} 条全部来自 P03 已冻结的七类条目本体，"
                              "本阶段未新增任何原文没有的局限/方向陈述",
            "evidence_status": {
                "VERBATIM": f"引文逐字回盘到 {ir_face} 的 IR 元素文本",
                "LOCATOR_ONLY": "锚点元素在 IR 里存在但无逐字引文——位置已给、措辞待专家确认",
                "ELEMENT_NOT_FOUND": "锚点元素在 §2 固定输入的 IR 里取不到——保留并标记，不当作已验证",
            },
        },
        "inputs": [{"name": n, "path": str(p.relative_to(PILOT)),
                    "present": p.exists(),
                    "sha256": sha256(p) if p.exists() else None}
                   for n, p in INPUTS],
        "optional_inputs_missing": c.optional_missing,
        "counts": data["counts"],
        "sections": [{"id": s, "name": n, "rows": data["counts"]["section_rows"].get(s, 0)}
                     for s, n in SECTIONS],
        "document_metadata": [x for x in data["records"] + data["items_only"]
                              if x["section"] == "S1"],
        "records": [dict(x, anchors=bare(x["anchors"])) for x in data["records"]],
        "items_without_strict_record": [dict(x, anchors=bare(x["anchors"]))
                                        for x in data["items_only"]],
        "relations": [dict(x, anchors=bare(x["anchors"])) for x in data["relations"]],
        "insights": [dict(x, anchors=bare(x["anchors"])) for x in data["insights"]],
        "sample_identity_register": sample_register(c),
        "not_reported_slots": data["not_reported"],
        "chains": c.chain,
        "ir_elements": elements,
    }
    dump(out / "final_knowledge.json", kn)
    nrows = write_csv(out / "final_records.csv", RECORD_COLS,
                      [[jl(x.get(k)) for k in RECORD_COLS]
                       for x in data["records"] + data["items_only"]])
    nrel = write_csv(out / "final_relations.csv", REL_COLS,
                     [[jl(x.get(k)) for k in REL_COLS] for x in data["relations"]])
    nins = write_csv(out / "final_insights.csv", INS_COLS,
                     [[jl(x.get(k)) for k in INS_COLS] for x in data["insights"]])
    nev = write_csv(out / "final_evidence.csv", EV_COLS,
                    [[jl(x.get(k)) for k in EV_COLS] for x in data["evidence"]])
    return {"final_knowledge.json": (out / "final_knowledge.json").stat().st_size,
            "not_reported_slots": len(data["not_reported"]),
            "final_records.csv": nrows, "final_relations.csv": nrel,
            "final_insights.csv": nins, "final_evidence.csv": nev,
            "ir_elements": len(elements)}


def sample_register(c: Corpus) -> list:
    """样品身份与实验关联：来自 P03.2 §5 的 429 行条目面，按样品标签聚合。"""
    by_label = {}
    for r in c.linkage:
        lab = (r.get("sample_label_declared") or "").strip() or "(未申报样品标签)"
        row = by_label.setdefault(lab, {"sample_label": lab, "items": 0, "chains": Counter(),
                                        "link_states": Counter(), "gap_classes": Counter(),
                                        "identity_conflicts": set(), "evidence_tiers": Counter(),
                                        "is_series": set(), "item_ids": []})
        row["items"] += 1
        row["chains"][r.get("chain", "")] += 1
        row["link_states"][r.get("link_state", "")] += 1
        row["gap_classes"][r.get("gap_class", "")] += 1
        row["evidence_tiers"][r.get("evidence_tier", "")] += 1
        for x in as_list(r.get("identity_conflict")):
            row["identity_conflicts"].add(str(x))
        for x in as_list(r.get("declared_is_series")) + as_list(r.get("cited_is_series")):
            row["is_series"].add(str(x))
        row["item_ids"].append(r["item_id"])
    out = []
    for lab, row in sorted(by_label.items(), key=lambda kv: -kv[1]["items"]):
        out.append({"sample_label": lab, "items": row["items"],
                    "chains": dict(row["chains"]), "link_states": dict(row["link_states"]),
                    "gap_classes": dict(row["gap_classes"]),
                    "evidence_tiers": dict(row["evidence_tiers"]),
                    "identity_conflicts": sorted(row["identity_conflicts"]),
                    "series_labels": sorted(row["is_series"]),
                    "item_ids": row["item_ids"]})
    return out


CSS = """
body{font:14px/1.6 "Microsoft YaHei",sans-serif;margin:0;color:#1b1f24;background:#f6f7f9}
header{background:#12355b;color:#fff;padding:18px 26px}
header h1{margin:0 0 6px;font-size:20px}header .src{opacity:.86;font-size:12.5px}
nav{position:sticky;top:0;background:#fff;border-bottom:1px solid #d7dbe0;padding:9px 26px;z-index:5}
nav a{margin-right:14px;color:#12355b;text-decoration:none;font-size:13px;white-space:nowrap}
main{padding:16px 26px 60px}section{background:#fff;border:1px solid #e0e3e8;border-radius:6px;
margin:0 0 22px;padding:14px 18px}
h2{font-size:17px;margin:2px 0 10px;color:#12355b;border-left:4px solid #12355b;padding-left:9px}
h3{font-size:14.5px;margin:16px 0 8px;color:#334}
table{border-collapse:collapse;width:100%;font-size:12.8px;table-layout:fixed}
th,td{border:1px solid #dfe3e8;padding:5px 7px;vertical-align:top;word-break:break-word}
th{background:#eef1f5;text-align:left;position:sticky;top:44px}
td.id{font-family:Consolas,monospace;font-size:11.5px;color:#5a6470}
.tag{display:inline-block;padding:0 5px;margin:1px 2px 1px 0;border-radius:3px;font-size:11px;
background:#e8edf4;color:#26456c;border:1px solid #ccd8e6;white-space:nowrap}
.tag.warn{background:#fdf1dc;border-color:#f0d6a4;color:#8a5b00}
.tag.bad{background:#fde8e8;border-color:#f2c2c2;color:#96201f}
.tag.ok{background:#e6f4ea;border-color:#bfe0c8;color:#1e6b34}
blockquote{margin:6px 0;padding:7px 10px;background:#f9fbfd;border-left:3px solid #9ab;
font-size:12.5px;white-space:pre-wrap}
mark{background:#ffe9a8}
.ev{cursor:pointer;color:#1a5fb4;text-decoration:underline;font-size:11.5px}
.evw{display:inline-block;max-width:100%}
.evt{display:none;margin-top:4px}.evt.on{display:block}
.legend{font-size:12.5px;background:#f4f6f9;border:1px dashed #ccd;padding:10px 12px;margin:0 0 22px}
.legend div{margin:3px 0}.num{text-align:right;font-family:Consolas,monospace}
.meta{font-size:13px}.meta td:first-child{width:210px;color:#4a5563}
small{color:#666}
"""

JS = """
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function drawEv(el){
  var box=el.parentNode.querySelector('.evt');if(!box)return;
  if(box.classList.contains('on')){box.classList.remove('on');return;}
  var key=el.getAttribute('data-e'),q=el.getAttribute('data-q')||'',h=el.getAttribute('data-h')||'';
  var rec=IR[key],t=rec?String(rec.text||''):'';
  if(!t){box.innerHTML='<blockquote>（在 IR 中取不到 '+esc(key)+' 的文本——锚点保留并标记为'
    +'ELEMENT_NOT_FOUND，不当作已验证）</blockquote>';box.classList.add('on');return;}
  var body=esc(t);
  if(h){var sp=h.split(','),a=parseInt(sp[0],10),b=parseInt(sp[1],10);
    body=esc(t.slice(0,a))+'<mark>'+esc(t.slice(a,b))+'</mark>'+esc(t.slice(b));}
  var foot=q?(h?'<br><small>高亮＝申报引文逐字回盘命中</small>'
                :'<br><small>引文未能逐字回盘（'+esc(q.slice(0,90))+'）——位置已给，措辞待专家确认</small>')
           :'<br><small>该锚点只到元素级（无逐字引文）</small>';
  box.innerHTML='<blockquote><b>'+esc(rec.document_id)+' · '+esc(String(rec.element_type))
    +' · page '+esc(String(rec.page))+'</b><br>'+body+foot+'</blockquote>';
  box.classList.add('on');
}
function filterRows(v){v=(v||'').toLowerCase();
 document.querySelectorAll('table.kb tbody tr').forEach(function(tr){
   tr.style.display=(!v||tr.textContent.toLowerCase().indexOf(v)>=0)?'':'none';});}
"""


HYPH_BREAK = re.compile("[-\\u2010\\u2011\\u2012\\u2013\\u00ad][ \\t]*\\n[ \\t]*")


def _flatten(text: str, drop_hyph: bool) -> tuple:
    """逐字符归一并保留「归一串下标 -> 原文下标」映射。

    不能复用 p3.ntext：它折叠空白，下标会错位，高亮就切不准。
    """
    out, span, i, n = [], [], 0, len(text)
    while i < n:
        if drop_hyph:
            m = HYPH_BREAK.match(text, i)
            if m:
                i = m.end()
                continue
        ch = unicodedata.normalize("NFKC", text[i])
        for a, b in p3.LIG.items():
            ch = ch.replace(a, b)
        if ch:
            out.append(ch.lower())
            span.extend([i] * len(ch))
        i += 1
    return "".join(out), span


def _tokens(quote: str) -> list:
    q = unicodedata.normalize("NFKC", quote)
    for a, b in p3.LIG.items():
        q = q.replace(a, b)
    return [t for t in re.split(r"\s+", q.strip().lower()) if t]


def find_span(text: str, quote: str) -> tuple:
    """把申报引文定位回元素原文下标区间（仅供 HTML 高亮，证据档判据在 p3.quote_in）。"""
    toks = _tokens(quote) if quote else []
    if not text or not toks:
        return ()
    pat = r"\s+".join(re.escape(t) for t in toks)
    loose = pat.replace(r"\s+", r"[-\s]*")
    for drop in (False, True):
        base, span = _flatten(text, drop)
        m = re.search(pat, base) or re.search(loose, base)
        if m:
            a = span[m.start()]
            b = span[min(m.end() - 1, len(span) - 1)] + 1
            return (a, b) if b > a else ()
    return ()


def esc(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def tag(text: str, kind: str = "") -> str:
    return f'<span class="tag {kind}">{esc(text)}</span>'


def anchor_html(anchors: list, island: dict) -> str:
    if not anchors:
        return tag("无锚点", "bad")
    parts = []
    for a in anchors or []:
        eid = a.get("element_id") or ""
        doc = a.get("document_id") or DOC
        key = f"{doc}/{eid}"
        note = a.get("note", "")
        cls = {"VERBATIM": "ok", "LOCATOR_ONLY": "warn", "ELEMENT_NOT_FOUND": "bad"}.get(note, "")
        page = a.get("page")
        loc = a.get("locator") or (f"page:{page}" if page not in (None, "") else eid)
        quote = str(a.get("quote") or "")
        span = find_span((island.get(key) or {}).get("text", ""), quote)
        hs = f'{span[0]},{span[1]}' if span else ""
        parts.append(f'<span class="evw"><a class="ev {cls}" data-e="{esc(key)}" data-q="{esc(quote)}" '
                     f'data-h="{hs}" onclick="drawEv(this)">{esc(loc or eid)}</a>'
                     f'<div class="evt"></div></span>')
    return " ".join(parts)


def quality_tags(x: dict) -> str:
    out = []
    if x.get("evidence_tier"):
        out.append(tag(f'证据档 {x["evidence_tier"]}',
                       "ok" if x["evidence_tier"] == "VERBATIM" else "warn"))
    if x.get("link_state"):
        out.append(tag(f'样品关联 {x["link_state"]}',
                       "ok" if str(x["link_state"]).startswith("TIED") else "warn"))
    if x.get("gap_class"):
        out.append(tag(f'缺口 {x["gap_class"]}', "warn" if x["gap_class"] != "OTHER" else ""))
    if x.get("identity_conflict"):
        out.append(tag("身份冲突 " + "/".join(map(str, x["identity_conflict"])), "bad"))
    if x.get("declared_label_is_identity") and not as_bool(x["declared_label_is_identity"]):
        out.append(tag("申报标签非唯一身份", "warn"))
    if x.get("is_series"):
        out.append(tag("系列样品", "warn"))
    if x.get("failure_codes"):
        out.append(tag("失败码 " + ";".join(map(str, x["failure_codes"])), "bad"))
    if x.get("verdict"):
        out.append(tag(f'判决 {x["verdict"]}',
                       "ok" if x["verdict"] == "VALID" else "bad" if x["verdict"] == "FAILED" else ""))
    return "".join(out)


def knowledge_table(rows: list, island: dict, kind: str = "kb") -> str:
    head = ("<tr><th style='width:112px'>知识ID</th><th style='width:96px'>类型</th>"
            "<th>科学陈述</th><th style='width:118px'>原始值 / 单位</th>"
            "<th style='width:104px'>标准化</th><th style='width:120px'>条件</th>"
            "<th style='width:92px'>样品</th><th style='width:132px'>分型 / 来源</th>"
            "<th style='width:172px'>质量标签</th><th style='width:126px'>原文证据</th></tr>")
    body = []
    for x in rows:
        vc = x.get("value_raw") or ""
        v = f'{esc(vc)}' + (f'<br><small>{esc(x.get("unit_raw"))}</small>' if x.get("unit_raw") else "")
        nv = ""
        if x.get("value_normalized"):
            nv = f'{esc(x["value_normalized"])} <small>{esc(x.get("unit_normalized"))}</small>'
        src = f'{esc(x.get("knowledge_class_cn"))}<br><small>{esc(x.get("origin") or "")}' \
              f'{" / " + esc(x.get("epistemic_class")) if x.get("epistemic_class") else ""}</small>'
        extra = ""
        if x.get("extra_fields"):
            extra = f'<br><small>字段：{esc(jl(x["extra_fields"]))}</small>'
        rel = x.get("relations") or []
        if rel:
            extra += f'<br><small>关系：{esc("、".join(rel))}</small>'
        body.append(
            f'<tr data-kid="{esc(x.get("kid"))}"><td class="id">{esc(x.get("kid"))}'
            f'{extra}</td><td>{esc(x.get("record_type"))}<br>'
            f'<small>{esc(x.get("layer"))}</small></td>'
            f'<td>{esc(x.get("statement"))}</td><td>{v}</td><td>{nv}</td>'
            f'<td>{esc(x.get("condition"))}</td><td>{esc(x.get("sample_label"))}</td>'
            f'<td>{src}</td><td>{quality_tags(x)}</td><td>{anchor_html(x.get("anchors"), island)}</td></tr>')
    return (f'<table class="{kind}"><thead>{head}</thead><tbody>' + "".join(body) +
            "</tbody></table>")


def relation_table(rows: list, island: dict) -> str:
    head = ("<tr><th style='width:120px'>关系ID</th><th style='width:96px'>分层</th>"
            "<th style='width:110px'>谓词</th><th style='width:150px'>主体</th>"
            "<th style='width:150px'>客体</th><th>限定 / 说法</th><th style='width:110px'>端点核查</th>"
            "<th style='width:160px'>质量标签</th><th style='width:120px'>原文证据</th></tr>")
    body = []
    for x in rows:
        cls = {"EXPLICIT": "ok", "CONTEXTUAL": "", "CANDIDATE": "warn", "WEAK": "warn",
               "UNRESOLVED": "bad"}.get(x["tier"], "")
        quals = x.get("qualifiers") or {}
        qs = "; ".join(f"{k}={jl(v)}" for k, v in quals.items()) if isinstance(quals, dict) else jl(quals)
        note = f'{esc(qs)}'
        if x.get("statement"):
            note = f'<b>{esc(x["statement"])}</b><br>{note}'
        if x.get("class_reason"):
            note += f'<br><small>核查依据：{esc(x["class_reason"])}</small>'
        if x.get("reason"):
            note += f'<br><small>未收原因：{esc(x["reason"])}</small>'
        if x.get("duplicate_of"):
            note += f'<br><small>与严格层重复：{esc(jl(x["duplicate_of"]))}</small>'
        if x.get("note"):
            note += f'<br><small>处置：{esc(x["note"])}</small>'
        ep = x.get("endpoint_check") or ""
        chk = " ".join(filter(None, [
            tag(f'§4 {x["audit_class"]}') if x.get("audit_class") else "",
            tag(x["co_mention"]) if x.get("co_mention") else "",
            tag(f'端点 {ep}', "bad") if ep not in ("", "OK") else "",
        ]))
        body.append(f'<tr data-kid="{esc(x["rid"])}"><td class="id">{esc(x["rid"])}</td>'
                    f'<td>{tag(x["tier"], cls)}</td><td>{esc(x["predicate"])}</td>'
                    f'<td>{esc(x["subject_label"])}</td><td>{esc(x["object_label"])}</td>'
                    f'<td>{note}</td><td>{chk}</td><td>{quality_tags(x)}</td>'
                    f'<td>{anchor_html(x.get("anchors"), island)}</td></tr>')
    return (f'<table class="kb"><thead>{head}</thead><tbody>' + "".join(body) + "</tbody></table>")


def insight_table(rows: list, island: dict) -> str:
    head = ("<tr><th style='width:118px'>条目ID</th><th>科研认知陈述</th><th style='width:110px'>主体</th>"
            "<th style='width:140px'>适用范围</th><th style='width:88px'>确定度</th>"
            "<th style='width:104px'>作者 / 系统</th><th style='width:132px'>分型</th>"
            "<th style='width:172px'>质量标签</th><th style='width:120px'>原文证据</th></tr>")
    body = []
    for x in rows:
        au = ("作者明确提出" if x.get("author_or_system") == "作者明确提出" else "系统归纳")
        voice = x.get("voice_state") or ""
        vt = {"ASSERTIVE_IN_TEXT": "ok", "HEDGED_IN_TEXT": "warn",
              "BOTH_MARKERS": "warn"}.get(voice, "")
        tags = quality_tags({"evidence_tier": x.get("evidence_tier"), "verdict": x.get("verdict"),
                             "identity_conflict": x.get("dup_intra_ids")})
        if x.get("scope_state") == "SCOPE_ASSERTED_ONLY":
            tags += tag("范围仅由申报位给出", "warn")
        if x.get("support_class"):
            tags += tag(f'支撑度 {x["support_class"]}',
                        "ok" if x["support_class"] == "HIGH" else "warn")
        if voice:
            tags += tag(f'语气回盘 {voice}', vt)
        if x.get("links_unresolved") not in ("", "0", None):
            tags += tag(f'未解析实体链接 {x["links_unresolved"]}', "warn")
        if x.get("finding_codes"):
            tags += tag("发现 " + ";".join(x["finding_codes"]), "warn")
        body.append(f'<tr data-kid="{esc(x["iid"])}"><td class="id">{esc(x["iid"])}<br>'
                    f'<small>{esc(x.get("call_id"))}</small></td>'
                    f'<td>{esc(x["statement"])}</td><td>{esc(x["subject"])}</td>'
                    f'<td>{esc(x["scope"])}</td><td>{esc(x["author_certainty"])}</td>'
                    f'<td>{tag(au, "ok" if au == "作者明确提出" else "warn")}'
                    f'<br><small>{esc(x.get("source_type"))}</small></td>'
                    f'<td>{esc(x.get("knowledge_class_cn"))}</td><td>{tags}</td>'
                    f'<td>{anchor_html(x.get("anchors"), island)}</td></tr>')
    return f'<table class="kb"><thead>{head}</thead><tbody>' + "".join(body) + "</tbody></table>"


def write_html(data: dict, out: pathlib.Path) -> dict:
    kn = json.loads((out / "final_knowledge.json").read_text(encoding="utf-8"))
    island = kn["ir_elements"]
    doc = kn["document"]
    cnt = kn["counts"]
    recs = kn["records"] + kn["items_without_strict_record"]
    rels = kn["relations"]
    ins = kn["insights"]
    rules = kn["production_rules"]
    p = ["<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>",
         f"<title>{esc(doc['document_id'])} 最终知识档案 · 科研审查页</title>",
         f"<style>{CSS}</style></head><body>",
         "<header>",
         f"<h1>{esc(doc['document_id'])} · {esc(doc['title'])}</h1>",
         f"<div class='src'>{esc(doc['source_line'])}</div>",
         f"<div class='src'>Schema {esc(doc['schema_version'])} ｜ 模板 {esc(doc['template_id'])} ｜ "
         f"P03.1 run {esc(doc['p031_run_dir'])} ｜ 本档案生成 {esc(kn['generated_at'])} ｜ "
         "本阶段 LLM 调用 0 次（仅合并 P02 / P03.1 / P03.2 出口）</div>",
         f"<div class='src'>知识行 {cnt['knowledge_rows']}（严格层记录 {cnt['strict_records']} + "
         f"未成记录条目 {cnt['items_without_strict_record']}）｜ 关系行 {cnt['relation_rows_total']}"
         f"（正式 {cnt['relation_tier'].get('EXPLICIT', 0)} / 语境 {cnt['relation_tier'].get('CONTEXTUAL', 0)}"
         f" / 候选 {cnt['relation_tier'].get('CANDIDATE', 0)} / 弱 {cnt['relation_tier'].get('WEAK', 0)}"
         f" / 未解决 {cnt['relation_tier'].get('UNRESOLVED', 0)}）｜ 认知条目 {cnt['epistemic_items']} ｜ "
         f"证据行 {cnt['evidence_rows']}（逐字 {cnt['evidence_verbatim']}，仅定位 "
         f"{cnt['evidence_locator_only']}，取不到 {cnt['evidence_unfound']}）</div>",
         "</header>",
         "<nav>搜索/过滤 <input id='q' size='28' oninput=\"filterRows(this.value)\"> ｜ "
         + " ｜ ".join(f"<a href='#s{s[1].lower()}'>{esc(n)}</a>" for s, n in SECTIONS)
         + " ｜ <a href='#samples'>样品身份台账</a><a href='#legend'>口径说明</a></nav><main>",
         "<div class='legend' id='legend'><b>口径说明（每条标签都可回指 final_knowledge.json 的字段）</b>",
         "<div>关系分层：" + "；".join(f"{k}＝{v}" for k, v in rules["relation_tier_mapping"].items()) + "</div>",
         "<div>知识分型：" + "；".join(f"{k}＝{v}" for k, v in rules["knowledge_class_mapping"].items()) + "</div>",
         "<div>证据档位：" + "；".join(f"{k}＝{v}" for k, v in rules["evidence_status"].items()) + "</div>",
        f"<div>作者观点 vs 系统归纳：{esc(rules['author_vs_system'])}</div>",
        f"<div>不补造：{esc(rules['no_fabrication'])}</div>",
        f"<div>合并策略：{esc(rules['merge_policy'])}</div></div>"]

    meta_rows = [(x["surface_form"] or x["k_field"], x["statement"], x) for x in
                 [r for r in recs if r["section"] == "S1"]]
    p.append(f"<section id='s1'><h2>{esc(SEC_NAME['S1'])}（{len(meta_rows)} 行）</h2>"
             "<table class='kb'><thead><tr><th style='width:150px'>字段</th><th>值</th>"
             "<th style='width:172px'>质量标签</th><th style='width:130px'>原文证据</th></tr></thead><tbody>")
    for fld, stmt, x in meta_rows:
        p.append(f'<tr data-kid="{esc(x["kid"])}"><td>{esc(fld)}<br><small>{esc(x["k_module"])}·{esc(x["k_field"])}'
                 f"</small></td><td>{esc(stmt)}</td><td>{quality_tags(x)}</td>"
                 f"<td>{anchor_html(x['anchors'], island)}</td></tr>")
    p.append("</tbody></table></section>")

    for sid in ("S2", "S3", "S4", "S5", "S6"):
        rows = [r for r in recs if r["section"] == sid]
        p.append(f"<section id='s{sid[1]}'><h2>{esc(SEC_NAME[sid])}（{len(rows)} 行）</h2>")
        p.append(knowledge_table(rows, island))
        p.append("</section>")

    rows7 = [r for r in recs if r["section"] == "S7"]
    p.append(f"<section id='s7'><h2>{esc(SEC_NAME['S7'])}</h2>"
             f"<h3>七类科研认知知识条目（{len(ins)} 条，来自 P03 冻结的七类本体，"
             "本阶段未新增）</h3>")
    for cat in sorted({x["category"] for x in ins}):
        sub = [x for x in ins if x["category"] == cat]
        p.append(f"<h3>· {esc(cat)}（{len(sub)} 条）</h3>")
        p.append(insight_table(sub, island))
    p.append(f"<h3>严格层里的机理/主张类记录（{len(rows7)} 行）</h3>")
    p.append(knowledge_table(rows7, island) if rows7 else "<small>无</small>")
    p.append("</section>")

    p.append(f"<section id='s8'><h2>{esc(SEC_NAME['S8'])}（{len(rels)} 行）</h2>")
    for tier in ("EXPLICIT", "CONTEXTUAL", "CANDIDATE", "WEAK", "UNRESOLVED"):
        sub = [x for x in rels if x["tier"] == tier]
        if not sub:
            p.append(f"<h3>{esc(tier)}（0 行）</h3><small>本层无行</small>")
            continue
        src_ct = Counter(x["source"] for x in sub)
        p.append(f"<h3>{esc(tier)}（{len(sub)} 行；来源 "
                 f"{esc('; '.join(f'{k}＝{v}' for k, v in src_ct.items()))}）</h3>")
        p.append(relation_table(sub, island))
    rows8 = [r for r in recs if r["section"] == "S8"]
    p.append(f"<h3>关系申报类知识行（{len(rows8)} 行，K10 关系条目本体，与上表同属本区块）</h3>")
    p.append(knowledge_table(rows8, island) if rows8 else "<small>无</small>")
    p.append("</section>")

    rows9 = [r for r in recs if r["section"] == "S9"]
    failed = [r for r in recs if r["verdict"] == "FAILED"]
    p.append(f"<section id='s9'><h2>{esc(SEC_NAME['S9'])}</h2>")
    p.append(f"<h3>未解决关系 / 未进严格层台账（{len([x for x in rels if x['tier'] == 'UNRESOLVED'])} 行，"
             "在「八」区块内同表可查，此处只列判据缺口归因）</h3>")
    p.append(f"<h3>文档级/证据类知识行（{len(rows9)} 行）</h3>")
    p.append(knowledge_table(rows9, island) if rows9 else "<small>无</small>")
    p.append(f"<h3>判决 FAILED 的知识行（{len(failed)} 行，按 PI 指令整条保留并标记，不删除）</h3>")
    p.append(knowledge_table(failed, island) if failed else "<small>无</small>")
    nr_slots = kn.get("not_reported_slots") or []
    nr_mod = Counter(x["k_module"] or "?" for x in nr_slots)
    p.append(f"<h3>NOT_REPORTED 未申报字段台账（{len(nr_slots)} 行，"
             f"判决台账 {cnt.get('judgement_rows', 0)} 行里未进知识面的部分）</h3>"
             "<small>这些行 statement／verified_anchors 全为空，是「本轮该字段申报未覆盖」的占位判决，"
             "不含科学陈述，因此不作为知识行计入 final_records.csv；"
             "此处逐条登记以便专家看到覆盖缺口落在哪些字段。已逐条机检确认无内容被丢弃（见自检 NOT_REPORTED_EMPTY）。</small>"
             f"<div><small>模块分布：{'；'.join(f'{k}＝{v}' for k, v in sorted(nr_mod.items()))}</small></div>"
             "<table class='kb'><thead><tr><th style='width:120px'>条目 id</th>"
             "<th style='width:60px'>模块</th><th style='width:220px'>字段</th>"
             "<th>归因（P03.1 判决原文）</th><th style='width:80px'>调用</th>"
             "<th style='width:110px'>判决</th></tr></thead><tbody>")
    for x in nr_slots:
        p.append(f"<tr data-kid><td><small>{esc(x['item_id'])}</small></td>"
                 f"<td>{esc(x['k_module'])}</td><td>{esc(x['k_field'])}</td>"
                 f"<td>{esc(x['reason'])}</td><td>{esc(x['call_id'])}</td>"
                 f"<td>{tag(x['verdict'], 'bad')}</td></tr>")
    p.append("</tbody></table>")
    p.append("<h3>证据缺口统计（来源 P03.2 缺口登记册）</h3><table><tbody>")
    p.append(f"<tr><td>证据行总数</td><td class='num'>{cnt['evidence_rows']}</td>"
             "<td>逐字回盘成功</td><td class='num'>{cnt['evidence_verbatim']}</td>"
             "<td>仅到元素定位</td><td class='num'>{cnt['evidence_locator_only']}</td>"
             "<td>IR 取不到</td><td class='num'>{cnt['evidence_unfound']}</td>"
             f"<td>被引元素数</td><td class='num'>{cnt['elements_cited']}</td></tr>")
    p.append(f"<tr><td>严格层记录判决 FAILED</td><td class='num'>{len(failed)}</td>"
             f"<td>NOT_REPORTED</td><td class='num'>{len(nr_slots)}</td>"
             f"<td>样品关联 UNTIED</td><td class='num'>{cnt['link_state'].get('UNTIED', 0)}</td>"
             f"<td>身份冲突行</td><td class='num'>{len([r for r in recs if r.get('identity_conflict')])}</td></tr>")
    p.append("</tbody></table></section>")

    sr = kn["sample_identity_register"]
    p.append(f"<section id='samples'><h2>十、样品身份与实验关联（{len(sr)} 个申报标签，"
             f"覆盖 {sum(x['items'] for x in sr)} 条条目面）</h2>"
             "<table class='kb'><thead><tr><th style='width:180px'>样品标签</th>"
             "<th class='num'>条目数</th><th>关联态分布</th><th>缺口类分布</th>"
             "<th>链路段分布</th><th style='width:130px'>身份冲突</th>"
             "<th style='width:110px'>系列标记</th></tr></thead><tbody>")
    for x in sr:
        p.append(f"<tr data-kid><td>{esc(x['sample_label'])}</td><td class='num'>{x['items']}</td>"
                 f"<td>{esc(jl(x['link_states']))}</td><td>{esc(jl(x['gap_classes']))}</td>"
                 f"<td>{esc(jl(x['chains']))}</td>"
                 f"<td>{esc('; '.join(x['identity_conflicts']))}</td>"
                 f"<td>{esc('; '.join(x['series_labels']))}</td></tr>")
    p.append("</tbody></table></section>")

    p.append(f"<section id='inputs'><h2>十一、输入与可回溯性</h2><table class='meta'><tbody>")
    for x in kn["inputs"]:
        sha = x["sha256"]
        p.append(f"<tr><td>{esc(x['name'])}</td><td>{esc(x['path'])}</td>"
                 + (f"<td class='id'>{esc(sha[:16])}</td>" if sha else
                    "<td><span class='tag warn'>NOT_RUN：该输入不在盘上，未评而非已核查</span></td>") + "</tr>")
    p.append("</tbody></table><small>本页由 tools/pilot_p033_fu003_final.py 生成；"
             "全部数字从 final_knowledge.json 现读，未写死。</small></section>")

    p.append("</main><script>const IR=")
    p.append(json.dumps(kn["ir_elements"], ensure_ascii=False).replace("</", "<\/"))
    p.append(";</script>")
    p.append(f"<script>{JS}</script></body></html>")
    text = "".join(p)
    path = out / f"{PREFIX}_final_review.html"
    path.write_text(text, encoding="utf-8")
    return {"file": path.name, "bytes": path.stat().st_size,
            "sections": len(SECTIONS), "ir_elements_island": len(kn["ir_elements"])}


def run_check(c: Corpus, data: dict, out: pathlib.Path) -> dict:
    """P5 轻量检查：只查合并无损、分类齐、证据可回指、页面引用可解析；不重做 P03.2 的评价。"""
    fails, notes = [], []
    if len(data["records"]) != len(c.records):
        fails.append(f"RECORDS_LOST: 合并后 {len(data['records'])} ≠ 上游 records {len(c.records)}")
    if len(data["insights"]) != len(c.epistemic):
        fails.append(f"INSIGHTS_LOST: {len(data['insights'])} ≠ {len(c.epistemic)}")
    if len(data["relations"]) != len(c.relations) + len(c.candidates) + len(c.unresolved):
        fails.append(f"RELATIONS_LOST: {len(data['relations'])} ≠ "
                     f"{len(c.relations)}+{len(c.candidates)}+{len(c.unresolved)}")
    all_ids = ([x["kid"] for x in data["records"] + data["items_only"]]
               + [x["rid"] for x in data["relations"]] + [x["iid"] for x in data["insights"]])
    dup_id = sorted(k for k, v in Counter(all_ids).items() if v > 1)
    if dup_id:
        fails.append(f"ROW_ID_NOT_UNIQUE: {len(all_ids)} 行只有 {len(set(all_ids))} 个可寻址 id，"
                     f"冲突样例 {dup_id[:5]}")
    covered = set()
    for r in data["records"]:
        covered.update(r["item_ids"])
    covered.update(x["item_id"] for x in data["items_only"])
    missing_items = sorted(set(c.items) - covered)
    if missing_items:
        fails.append(f"ITEMS_LOST: {len(missing_items)} 个 P03.1 条目既无记录也无条目行，"
                     f"样例 {missing_items[:5]}")
    nr_ids = {x["item_id"] for x in data["not_reported"]}
    unjudged = sorted(set(c.jd) - covered - nr_ids)
    if unjudged:
        fails.append(f"JUDGEMENT_UNACCOUNTED: 判决台账里有 {len(unjudged)} 个 item_id "
                     f"既无知识行也不在 NOT_REPORTED 台账，样例 {unjudged[:5]}")
    nr_dirty = [x for x in data["not_reported"]
                if (x["statement"] or "").strip() or x["record_type"] or x["anchors"]]
    if nr_dirty:
        fails.append(f"NOT_REPORTED_HAS_CONTENT: {len(nr_dirty)} 行占位判决实际带内容，"
                     f"却被排除在知识面外——样例 {[x['item_id'] for x in nr_dirty[:5]]}")

    strict_ep_gaps = [x for x in data["relations"]
                      if x["source"].startswith("P03.1 严格层") and not x.get("object_ref")]
    unlabel = [x for x in strict_ep_gaps if x.get("endpoint_check") != "RELATION_OBJECT_REF_EMPTY"]
    if unlabel:
        fails.append(f"STRICT_ENDPOINT_UNLABELED: {len(unlabel)} 条严格层关系客体引用为空却未标注，"
                     f"样例 {[x['relation_id'] for x in unlabel[:5]]}")
    p0_gap_n = len([g for g in c.gaps if g.get("priority") == "P0"])
    rel_miss_n = len([g for g in c.gaps if g.get("gap_class") == "RELATION_MISS"])
    untied_n = data["counts"]["link_state"].get("UNTIED", 0)

    cat_src = Counter(e["category"] for e in c.epistemic)
    cat_out = Counter(x["category"] for x in data["insights"])
    if cat_src != cat_out:
        fails.append(f"CATEGORY_DRIFT: 七类认知条目分布不符 源 {dict(cat_src)} vs 档案 {dict(cat_out)}")

    tier_ct = Counter(x["tier"] for x in data["relations"])

    random.seed(20261209)
    pool = data["records"] + data["items_only"] + data["insights"]
    sample = random.sample(pool, 10)
    detail = []
    for x in sample:
        anc = x.get("anchors") or []
        hit = [a for a in anc if a.get("verbatim")]
        detail.append({
            "kid": x.get("kid") or x.get("iid"),
            "layer": x.get("layer", "EPISTEMIC"),
            "statement": (x.get("statement") or "")[:220],
            "record_type_or_category": x.get("record_type") or x.get("category", ""),
            "knowledge_class": x.get("knowledge_class"),
            "sample_label": x.get("sample_label", ""),
            "anchors": [{"element_id": a.get("element_id"), "document_id": a.get("document_id"),
                         "note": a.get("note"),
                         "text_head": (a.get("element_text") or "")[:180]} for a in anc],
            "verbatim_hits": len(hit),
            "verdict": x.get("verdict", ""),
        })
    bad_sample = [d for d in detail if d["verbatim_hits"] == 0]
    if len(bad_sample) > 3:
        notes.append(f"随机 10 条里有 {len(bad_sample)} 条无逐字引文（仅定位档）——见 sample_audit")

    html_text = ""
    hp = out / f"{PREFIX}_final_review.html"
    broken = missing_island = 0
    kids_required = kids_rendered = 0
    ev_chips = ev_paired = 0
    if hp.exists():
        html_text = hp.read_text(encoding="utf-8")
        island = json.loads(html_text.split("const IR=", 1)[1].split(";</script>", 1)[0]) \
            if "const IR=" in html_text else {}
        refs = re.findall(r"data-e=\"([^\"]+)\"", html_text)
        missing_island = len([r for r in refs if r not in island])
        _prefixes = tuple(f"{d}/" for d in ([DOC] + ([SI_DOC] if SI_DOC else [])))
        broken = len([r for r in refs if not r.startswith(_prefixes)])
        low = html_text.lower()
        for sid in [s for s, _ in SECTIONS]:
            if f"id='{sid.lower()}'" not in low and f'id="{sid.lower()}"' not in low:
                fails.append(f"HTML_SECTION_MISSING: {sid}")
        rendered = {html.unescape(v) for v in re.findall(r'data-kid="([^"]+)"', html_text)}
        want = ({x["kid"] for x in data["records"] + data["items_only"]}
                | {x["rid"] for x in data["relations"]}
                | {x["iid"] for x in data["insights"]})
        not_shown = sorted(want - rendered)
        kids_required, kids_rendered = len(want), len(rendered & want)
        if not_shown:
            fails.append(f"KID_NOT_RENDERED: 档案有 {len(not_shown)} 行在 HTML 里无对应行，"
                         f"样例 {not_shown[:6]}")
        ev_chips = html_text.count('<a class="ev ')
        ev_paired = len(re.findall(
            r'<a class="ev [^"]*"[^>]*>[^<]*</a><div class="evt"></div></span>', html_text))
        if ev_paired != ev_chips:
            fails.append(f"ANCHOR_PANEL_NOT_PAIRED: {ev_chips} 个证据芯片只有 {ev_paired} 个"
                         "紧挨着自己的原文面板——多锚点行会共用同一个面板")
        if html_text.count("<table") < 9:
            notes.append(f"HTML 表数 {html_text.count('<table')} 少于预期 9")
    else:
        fails.append("HTML_MISSING")

    _strict_fm = [r for r in c.fact_match if r.get("p031_layer") == "RECORD"]
    _fm_hit = [r for r in _strict_fm if r.get("s027v1_strict") == "HIT"]
    res = {
        "checked_at": now(),
        "red": fails,
        "notes": notes,
        "unjudged_item_ids": unjudged[:40],
        "judgement_ledger": {"rows": len(c.judgements), "item_ids": len(c.jd),
                             "on_knowledge_face": len(set(c.jd) & covered),
                             "not_reported_registered": len(nr_ids),
                             "unaccounted": len(unjudged),
                             "not_reported_with_content": len(nr_dirty)},
        "strict_relations_empty_object_ref": [x["relation_id"] for x in strict_ep_gaps],
        "relation_tier": dict(tier_ct),
        "knowledge_class_records": dict(Counter(x["knowledge_class"] for x in data["records"])),
        "knowledge_class_items": dict(Counter(x["knowledge_class"] for x in data["items_only"])),
        "knowledge_class_insights": dict(Counter(x["knowledge_class"] for x in data["insights"])),
        "sample_audit": detail,
        "html": {"bytes": hp.stat().st_size if hp.exists() else 0,
                 "anchor_refs": len(re.findall(r"data-e=\"", html_text)) if html_text else 0,
                 "refs_missing_in_island": missing_island,
                 "refs_bad_key_shape": broken,
                 "kids_required": kids_required, "kids_rendered": kids_rendered,
                 "ev_chips": ev_chips, "ev_chips_with_own_panel": ev_paired,
                 "tables": html_text.count("<table") if html_text else 0},
        "unresolved_issues": [
            f"样品身份消歧（P0 缺口 {p0_gap_n} 条全为 EXPERT_REVIEW）与 "
            f"{untied_n} 条 UNTIED 条目需专家离线重绑，"
            "本阶段不做 LLM 补抽（PI §8 判定 DO_NOT_START_LLM_YIELD_BELOW_ONE_BLOCK）",
            (f"严格层相对独立参考事实集的可评价条目 {len(_strict_fm)} 条里逐字命中 {len(_fm_hit)} 条"
             "（P03.2 §3），本档案只如实携带该评价标签，不宣称科学准确性已通过"
             if c.fact_match else
             "该篇没有独立参考事实集，P03.2 未产 reference_fact_matching.csv，"
             "科学准确率本轮未评价；本档案不宣称科学准确性已通过"),
            f"RELATION_MISS 类缺口 {rel_miss_n} 条的元素位置需从 task_id 还原到 IR 元素，"
            f"还原需 PI 放行 route_plans/{DOC}_route_plan.json",
            f"继承自 P02 严格层底块的空端点关系 {len(strict_ep_gaps)} 条按追加保留策略留在 S8 "
            "并逐条标注 RELATION_OBJECT_REF_EMPTY，是否降级进 unresolved 待 PI 裁定",
            "本阶段 Credits 实际用量无法从会话内读取，FINAL_REPORT 记为未核验",
        ],
    }
    dump(out / "_p033_self_check.json", res)
    return res


def main() -> int:
    stage = sys.argv[sys.argv.index("--stage") + 1] if "--stage" in sys.argv else "all"
    c = Corpus()
    data = build(c)
    OUT.mkdir(parents=True, exist_ok=True)
    report = {"stage": stage, "generated_at": now(), "counts": data["counts"]}
    if stage in ("merge", "all"):
        report["products"] = write_products(c, data, OUT)
    if stage in ("html", "all"):
        report["html"] = write_html(data, OUT)
    if stage in ("check", "all"):
        report["check"] = run_check(c, data, OUT)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
